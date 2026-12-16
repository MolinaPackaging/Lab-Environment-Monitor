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
from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

__version__ = "0.8.0"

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
    "title": "Lab 1",
    "notice": "Preview with simulated data. Nothing is being measured.",
    "data_dir": "",
    "sync_dir": "",
    "sync_minutes": 5,
    "default_hours": 24,
    "fullscreen": False,
    "points": [
        {"name": "Chamber 1 (reach-in)", "device": "Tenney TC30, Watlow F4T", "driver": "demo",
         "activity": "ISTA 3A conditioning, until Friday", "interval_s": 5,
         "demo": {"temperature": 23.0, "relative_humidity": 52.6,
                  "temperature_setpoint": 23.0, "relative_humidity_setpoint": 50.0},
         "tolerances": {"temperature": 1.0, "relative_humidity": 2.0}},
        {"name": "Chamber 2 (walk-in)", "device": "Tenney walk-in, Synergy Quattro", "driver": "demo",
         "activity": "Standard conditioning", "interval_s": 5,
         "demo": {"temperature": 23.0, "relative_humidity": 50.0,
                  "temperature_setpoint": 23.0, "relative_humidity_setpoint": 50.0},
         "tolerances": {"temperature": 1.0, "relative_humidity": 2.0}},
        {"name": "Walk-in fridge", "device": "Simulated sensor", "driver": "demo", "interval_s": 5,
         "demo": {"temperature": 5.0},
         "targets": {"temperature": {"target": 5.0, "tolerance": 2.0}}},
        {"name": "Reference probe", "device": "Vaisala TMP1", "driver": "demo", "interval_s": 5,
         "optional": True, "decimals": 2, "demo": {"offline": True}},
    ]
}


# ---------------------------------------------------------------------------
#  Drivers: one function per kind of device.
#  Each returns a list of (sensor, quantity, value) tuples. A quantity that
#  starts with "_" is a status text for the display (such as "_profile"),
#  not a measurement, and is not logged.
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
        try:                             # status only, shown on the tile, not logged
            readings.append((sensor, "_profile", _ask(sock, ":PROGRAM:SELECTED:STATE?")))
        except OSError:
            pass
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
    if base.get("offline"):
        raise OSError("simulated: not connected")
    seed = (sum(map(ord, point.get("name", ""))) % 17) / 3.0
    temp = demo_value(base.get("temperature", 23.0), 0.6, now, seed) + random.uniform(-0.05, 0.05)
    out = [("probe1", "temperature", round(temp, 1))]
    if "relative_humidity" in base:
        rh = demo_value(base["relative_humidity"], 1.6, now, seed + 1.0) + random.uniform(-0.2, 0.2)
        out.append(("probe1", "relative_humidity", round(rh, 1)))
    for key in ("temperature_setpoint", "relative_humidity_setpoint"):
        if key in base:
            out.append(("probe1", key, float(base[key])))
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
                if base.get("offline"):
                    continue
                seed = (sum(map(ord, point["name"])) % 17) / 3.0
                for step in range(48 * 60, 0, -1):
                    epoch = now - step * 60
                    self._remember(point["name"], "temperature", epoch,
                                   demo_value(base.get("temperature", 23.0), 0.6, epoch, seed))
                    if "relative_humidity" in base:
                        self._remember(point["name"], "relative_humidity", epoch,
                                       demo_value(base["relative_humidity"], 1.6, epoch, seed + 1.0))
                    for key in ("temperature_setpoint", "relative_humidity_setpoint"):
                        if key in base:
                            self._remember(point["name"], key, epoch, float(base[key]))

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
        self.info: dict[str, str] = {}          # status texts, such as the F4T profile state

    def run(self) -> None:
        interval = max(2.0, float(self.point.get("interval_s", 30)))
        driver = DRIVERS.get(self.point.get("driver", ""))
        sensor = point_sensor(self.point)
        while not self.stop_event.is_set():
            started = time.monotonic()
            try:
                if driver is None:
                    raise ValueError(f"unknown driver '{self.point.get('driver')}'")
                raw = driver(self.point)
                self.info = {q[1:]: str(v) for _s, q, v in raw if q.startswith("_")}
                readings = [r for r in raw if r[0] == sensor and not r[1].startswith("_")]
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
#  Settings: reading the settings window's fields and writing the file.
#  Plain functions, so they can be tested without a window.
# ---------------------------------------------------------------------------

DRIVER_LABELS = {
    "quattro": "Chamber with Synergy Quattro controller",
    "f4t": "Chamber with Watlow F4T controller",
    "ithx": "Room sensor, Omega iTHX-SD",
    "vaisala": "Vaisala probe on its USB adapter",
    "demo": "Simulated (for trying things out)",
}
DEFAULT_PORTS = {"quattro": 5000, "f4t": 5025, "ithx": 2000}
NETWORK_DRIVERS = ("quattro", "f4t", "ithx")
SETPOINT_DRIVERS = ("quattro", "f4t")         # the controller reports its own setpoint
QUANTITIES = ("temperature", "relative_humidity")


def _number(text, what: str, low=None, high=None, integer: bool = False,
            blank_ok: bool = False):
    text = str(text if text is not None else "").strip()
    if text == "":
        if blank_ok:
            return None
        raise ValueError(f"{what} is empty")
    try:
        value = int(text) if integer else float(text.replace(",", "."))
    except ValueError:
        raise ValueError(f"{what} must be a {'whole ' if integer else ''}number") from None
    if (low is not None and value < low) or (high is not None and value > high):
        raise ValueError(f"{what} must be between {low:g} and {high:g}")
    return value


def form_from_point(point: dict) -> dict:
    """The settings window's fields for one point, all as text."""
    driver = point.get("driver", "quattro")
    form = {
        "name": point.get("name", ""),
        "driver": driver,
        "device": point.get("device", ""),
        "activity": point.get("activity", ""),
        "host": point.get("host", ""),
        "port": str(point.get("port", DEFAULT_PORTS.get(driver, ""))),
        "serial_port": point.get("serial_port", "usb"),
        "interval_s": str(point.get("interval_s", 30)),
        "optional": bool(point.get("optional", False)),
        "decimals": str(point.get("decimals", 1)),
    }
    tolerances = point.get("tolerances") or {}
    targets = point.get("targets") or {}
    for quantity in QUANTITIES:
        spec = targets.get(quantity) or {}
        tol = spec.get("tolerance", tolerances.get(quantity, ""))
        form["target_" + quantity] = "" if spec.get("target") is None else f"{spec['target']:g}"
        form["tol_" + quantity] = "" if tol in ("", None) else f"{float(tol):g}"
    return form


def point_from_form(form: dict, original: Optional[dict] = None) -> dict:
    """One point's settings from the window's fields. Settings the window does
    not show are kept from the original. Raises ValueError with a message a
    person can act on."""
    point = json.loads(json.dumps(original or {}))
    name = str(form.get("name", "")).strip()
    if not name:
        raise ValueError("Every point needs a name")
    driver = form.get("driver", "")
    if driver not in DRIVER_LABELS:
        raise ValueError(f"{name}: choose the kind of device")
    point["name"] = name
    point["driver"] = driver
    for key in ("device", "activity"):
        text = str(form.get(key, "")).strip()
        if text:
            point[key] = text
        else:
            point.pop(key, None)
    point["interval_s"] = _number(form.get("interval_s"), f"{name}: read every", 5, 3600,
                                  integer=True)
    if driver in NETWORK_DRIVERS:
        host = str(form.get("host", "")).strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.\-]*", host):
            raise ValueError(f"{name}: the address is missing or not valid")
        point["host"] = host
        point["port"] = _number(form.get("port") or DEFAULT_PORTS[driver], f"{name}: port",
                                1, 65535, integer=True)
    else:
        point.pop("host", None)
        point.pop("port", None)
    if driver == "vaisala":
        point["serial_port"] = str(form.get("serial_port", "")).strip() or "usb"
    else:
        point.pop("serial_port", None)

    label = {"temperature": "temperature", "relative_humidity": "humidity"}
    if driver in SETPOINT_DRIVERS:
        tolerances = {}
        for quantity in QUANTITIES:
            tol = _number(form.get("tol_" + quantity), f"{name}: {label[quantity]} tolerance",
                          0, 100, blank_ok=True)
            if tol is not None:
                tolerances[quantity] = tol
        point.pop("targets", None)
        if tolerances:
            point["tolerances"] = tolerances
        else:
            point.pop("tolerances", None)
    else:
        targets = {}
        for quantity in QUANTITIES:
            target = _number(form.get("target_" + quantity), f"{name}: {label[quantity]} target",
                             -100, 300, blank_ok=True)
            tol = _number(form.get("tol_" + quantity), f"{name}: {label[quantity]} tolerance",
                          0, 100, blank_ok=True)
            if (target is None) != (tol is None):
                raise ValueError(f"{name}: give both a {label[quantity]} target and a "
                                 f"tolerance, or neither")
            if target is not None:
                targets[quantity] = {"target": target, "tolerance": tol}
        point.pop("tolerances", None)
        if targets:
            point["targets"] = targets
        else:
            point.pop("targets", None)

    if form.get("optional"):
        point["optional"] = True
    else:
        point.pop("optional", None)
    decimals = _number(form.get("decimals") or 1, f"{name}: decimals", 0, 3, integer=True)
    if decimals == 1:
        point.pop("decimals", None)
    else:
        point["decimals"] = decimals
    return point


def check_points(points: list[dict]) -> None:
    names = [p["name"].casefold() for p in points]
    for name in names:
        if names.count(name) > 1:
            raise ValueError(f'Two points are called "{name}". Names must differ, '
                             'because the data files use them.')


def save_config(path: Path, config: dict) -> None:
    """Write the settings file, keeping the previous one as .bak."""
    text = json.dumps(config, indent=2, ensure_ascii=False) + "\n"
    if path.exists():
        shutil.copyfile(path, path.with_name(path.name + ".bak"))
    temp = path.with_name(path.name + ".part")
    temp.write_text(text, encoding="utf-8")
    os.replace(temp, path)


def describe_readings(readings: list) -> str:
    """One line for the settings window's "Test reading" button."""
    values = {q: v for _s, q, v in readings}
    parts = []
    if "temperature" in values:
        parts.append(f"{values['temperature']:.2f} °C")
    if "relative_humidity" in values:
        parts.append(f"{values['relative_humidity']:.1f} %")
    setpoints = [f"{values[q]:g}" for q in ("temperature_setpoint", "relative_humidity_setpoint")
                 if q in values]
    if setpoints:
        parts.append("setpoint " + " / ".join(setpoints))
    if "_profile" in values:
        parts.append(f"profile {values['_profile']}")
    return "  ·  ".join(parts) if parts else "answered, but with no values"


# ---------------------------------------------------------------------------
#  What the display says about a point
# ---------------------------------------------------------------------------

PROFILE_WORDS = {"RUNNING": "Profile running", "RUN": "Profile running",
                 "HOLD": "Profile on hold", "PAUSE": "Profile paused",
                 "PAUSED": "Profile paused", "WAIT": "Profile waiting"}


def status_headline(kind: str, label: str) -> str:
    if kind == "good":
        return "IN RANGE" if label == "In range" else "READING"
    if kind == "critical" and label.startswith("No data yet"):
        return "NOT READING"
    if kind == "idle":
        return "NOT CONNECTED"
    return label.upper()


def overall_summary(kinds: list[str]) -> tuple[str, str, str]:
    """(kind, text, extra) for the banner at the top of the window."""
    active = [k for k in kinds if k != "idle"]
    idle = len(kinds) - len(active)
    bad, warn = active.count("critical"), active.count("warning")
    if not kinds:
        return "idle", "NO POINTS SET UP", ""
    if bad:
        kind, text = "critical", f"{bad} NOT READING" + (f"  ·  {warn} OUT OF RANGE" if warn else "")
    elif warn:
        kind, text = "warning", f"{warn} OUT OF RANGE"
    elif active:
        kind, text = "good", "ALL NORMAL" if len(active) == 1 else f"ALL {len(active)} NORMAL"
    else:
        kind, text = "idle", "NOTHING CONNECTED"
    extra = f"{idle} not connected" if idle and active else ""
    return kind, text, extra


def describe_activity(point: dict, info: dict) -> str:
    parts = [str(point.get("activity", "")).strip()]
    state = str(info.get("profile", "")).strip().upper()
    if state:
        parts.append(PROFILE_WORDS.get(state.split()[0], ""))
    return "  ·  ".join(p for p in parts if p)


def band_segments(point: dict, store: "Store", quantity: str, since: float,
                  now: float) -> list[tuple[float, float, float, float]]:
    """(start, end, low, high) pieces of the allowed band, following the setpoint."""
    spec = (point.get("targets") or {}).get(quantity)
    if spec:
        target, tol = float(spec["target"]), float(spec["tolerance"])
        return [(since, now, target - tol, target + tol)]
    tol = (point.get("tolerances") or {}).get(quantity)
    if tol is None:
        return []
    tol = float(tol)
    times, values = store.get(point["name"], quantity + "_setpoint", 0)
    if not times:
        return []
    first = max(0, bisect_right(times, since) - 1)
    end_of_data = min(now, times[-1] + 3 * float(point.get("interval_s", 30)) + 60)
    segments = []
    start, current = max(times[first], since), values[first]
    for epoch, value in zip(times[first + 1:], values[first + 1:]):
        if value != current:
            segments.append((start, epoch, current - tol, current + tol))
            start, current = epoch, value
    segments.append((start, end_of_data, current - tol, current + tol))
    return [s for s in segments if s[1] > since]


def in_range_share(point: dict, store: "Store", hours: float = 24.0) -> Optional[float]:
    """Share of readings in the last hours that were inside the band (the worse
    of temperature and humidity), or None when nothing is checked."""
    since = time.time() - hours * 3600
    worst = None
    for quantity in QUANTITIES:
        times, values = store.get(point["name"], quantity, since)
        if not times:
            continue
        spec = (point.get("targets") or {}).get(quantity)
        if spec:
            fixed, tol = float(spec["target"]), float(spec["tolerance"])
            sp_times, sp_values = [], []
        else:
            tol = (point.get("tolerances") or {}).get(quantity)
            sp_times, sp_values = store.get(point["name"], quantity + "_setpoint", 0)
            if tol is None or not sp_times:
                continue
            fixed, tol = None, float(tol)
        inside = counted = 0
        for epoch, value in zip(times, values):
            if fixed is None:
                index = bisect_right(sp_times, epoch) - 1
                if index < 0:
                    continue
                target = sp_values[index]
            else:
                target = fixed
            counted += 1
            inside += abs(value - target) <= tol + 1e-9
        if counted:
            share = inside / counted
            worst = share if worst is None else min(worst, share)
    return worst


def ago(epoch: float) -> str:
    seconds = max(0, int(time.time() - epoch))
    if seconds < 90:
        return f"{seconds} s ago"
    if seconds < 90 * 60:
        return f"{seconds // 60} min ago"
    return f"at {datetime.fromtimestamp(epoch):%H:%M}"


# ---------------------------------------------------------------------------
#  Window
#  Colours follow the CPULD design system (Virginia Tech brand values):
#  a maroon band on top, burnt orange only for small marks, Hokie Stone text,
#  square corners, no shadows. Colour on a tile means a problem; a point that
#  is fine stays plain.
# ---------------------------------------------------------------------------

MAROON = "#861f41"
MAROON_DARK = "#6b1934"
BURNT_ORANGE = "#e5751f"
INK = "#3b3c3e"
WHITE = "#ffffff"
ON_MAROON_MUTED = "#ecd3db"
STATUS_FILL = {"warning": "#f7ea48", "critical": "#ce0058"}     # triumphant yellow, boundless pink
ON_STATUS = {"warning": INK, "critical": WHITE}
STATUS_COLOR = {"good": "#3b3c3e", "warning": "#f7ea48", "critical": "#ce0058",
                "idle": "#75787b"}
SERIES = {"temperature": BURNT_ORANGE, "relative_humidity": "#508590"}   # sustainable teal
THEMES = {
    "light": {"bg": "#ffffff", "tile": "#f3f1ef", "line": "#d7d2cb", "grid": "#e5e1e6",
              "band": "#e2dfda", "ink": INK, "muted": "#5e6062", "faded": "#9a9b9c",
              "heading": MAROON, "setpoint": "#75787b", "hover": MAROON,
              "warn_mark": INK, "press": "#e5e1e6"},
    "dark": {"bg": "#1e1b1c", "tile": "#2a2627", "line": "#4a4446", "grid": "#3a3436",
             "band": "#3d3739", "ink": "#f3f1ee", "muted": "#b5b2ae", "faded": "#77716f",
             "heading": "#f3f1ee", "setpoint": "#8f8b88", "hover": BURNT_ORANGE,
             "warn_mark": "#f7ea48", "press": "#3a3436"},
}
CHART_TITLE = {"temperature": "Temperature", "relative_humidity": "Relative humidity"}
QUANTITY_NAME = {"temperature": "Temperature", "relative_humidity": "Humidity"}
UNIT_SHORT = {"temperature": "°C", "relative_humidity": "%"}
MIN_SPAN = {"temperature": 2.0, "relative_humidity": 6.0}
SEP = "  |  "                         # CPULD joins facts with a spaced pipe


def theme_name(config: dict) -> str:
    name = str(config.get("theme", "light")).strip().lower()
    return name if name in THEMES else "light"


def resource_dir() -> Path:
    """Where files packed with the program are: beside the script, or inside the .exe."""
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))


def load_brand_fonts() -> list[Path]:
    """Make the bundled Rubik font (the web stand-in for VT's Acherus Grotesque)
    available to this program only. Nothing is installed on the PC. Returns the
    files that were loaded; without them the window uses the system font."""
    files = sorted((resource_dir() / "fonts").glob("*.ttf"))
    loaded = []
    for path in files:
        try:
            if sys.platform == "win32":
                import ctypes
                if ctypes.windll.gdi32.AddFontResourceExW(str(path), 0x10, 0):   # FR_PRIVATE
                    loaded.append(path)
            elif sys.platform == "darwin":
                import ctypes
                cf = ctypes.cdll.LoadLibrary(
                    "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
                ct = ctypes.cdll.LoadLibrary(
                    "/System/Library/Frameworks/CoreText.framework/CoreText")
                cf.CFURLCreateFromFileSystemRepresentation.restype = ctypes.c_void_p
                cf.CFURLCreateFromFileSystemRepresentation.argtypes = [
                    ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_bool]
                ct.CTFontManagerRegisterFontsForURL.argtypes = [
                    ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p]
                raw = str(path).encode()
                url = cf.CFURLCreateFromFileSystemRepresentation(None, raw, len(raw), False)
                if url and ct.CTFontManagerRegisterFontsForURL(url, 1, None):   # this process
                    loaded.append(path)
            else:
                import ctypes
                import ctypes.util
                fc = ctypes.CDLL(ctypes.util.find_library("fontconfig") or "libfontconfig.so.1")
                fc.FcConfigAppFontAddFile.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
                if fc.FcConfigAppFontAddFile(None, str(path).encode()):
                    loaded.append(path)
        except Exception:
            pass
    return loaded


def sharp_on_windows() -> None:
    """Tell Windows the program draws at the screen's real resolution, so text
    is not stretched and blurred on scaled (125 %, 150 %) displays."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            import ctypes
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def run_window(config: dict, store: Store, pollers: list[Poller],
               syncer: Optional[Syncer], events: "queue.Queue", demo: bool,
               exit_after: float = 0.0, config_path: Optional[Path] = None,
               start_view: str = "overview") -> str:
    """Show the display. Returns "closed", "restart" (settings were saved),
    "retheme" (switch between light and dark) or "failed" (an error during a
    self-test)."""
    import tkinter as tk
    from tkinter import font as tkfont

    import matplotlib
    matplotlib.use("TkAgg")
    import matplotlib.dates as mdates
    from matplotlib import font_manager
    from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
    from matplotlib.figure import Figure

    C = THEMES[theme_name(config)]
    points = config["points"]
    state = {"view": "overview", "selected": 0, "hours": int(config.get("default_hours", 24)),
             "dirty": True, "last_draw": 0.0, "last_input": time.time(),
             "result": "closed", "shares": {}, "shares_at": 0.0, "hover_tile": None}
    tile_hours = float(config.get("tile_hours", 24))
    back_after = float(config.get("overview_after_min", 3)) * 60
    statuses: list[tuple[str, str, str]] = [("idle", "", "") for _ in points]

    sharp_on_windows()
    brand_fonts = load_brand_fonts()
    root = tk.Tk()
    root.title(config.get("title", "Lab Environment Monitor"))
    root.configure(bg=C["bg"])
    ui = max(1.0, root.winfo_fpixels("1i") / 96.0)     # screen scaling, 1.0 = 100 %

    def S(value: float) -> int:
        return int(round(value * ui))

    screen_w, screen_h = root.winfo_screenwidth(), root.winfo_screenheight()
    root.geometry(f"{max(S(900), min(S(1440), screen_w - S(60)))}"
                  f"x{max(S(600), min(S(900), screen_h - S(90)))}")
    root.minsize(S(860), S(560))
    if config.get("fullscreen"):
        root.attributes("-fullscreen", True)
    root.bind("<F11>", lambda _e: root.attributes(
        "-fullscreen", not root.attributes("-fullscreen")))

    available = set(tkfont.families(root))
    family = next((f for f in ("Rubik", "Segoe UI", "Helvetica Neue", "SF Pro Text", "Inter",
                               "Roboto", "Arial", "DejaVu Sans", "Liberation Sans")
                   if f in available),
                  tkfont.nametofont("TkDefaultFont").actual("family"))
    chart_family = ["DejaVu Sans"]
    for path in brand_fonts:
        try:
            font_manager.fontManager.addfont(str(path))
        except Exception:
            pass
    try:
        font_manager.findfont(font_manager.FontProperties(family=family), fallback_to_default=False)
        chart_family = [family, "DejaVu Sans"]
    except Exception:
        pass
    fonts: dict = {}

    def font(px: float, bold: bool = False):
        """A font sized in screen pixels (callers scale fixed sizes with S)."""
        key = (max(7, int(px)), bold)
        if key not in fonts:
            fonts[key] = tkfont.Font(root, family=family, size=-key[0],
                                     weight="bold" if bold else "normal")
        return fonts[key]

    def fit(text: str, px: float, bold: bool, width: float, min_px: float = 10):
        """Largest font up to px that fits the width; shorten the text if needed."""
        px = int(px)
        while px > min_px and font(px, bold).measure(text) > width:
            px = max(int(min_px), int(px * 0.92))
        chosen = font(px, bold)
        if chosen.measure(text) > width:
            while len(text) > 1 and chosen.measure(text + "…") > width:
                text = text[:-1]
            text = text.rstrip() + "…"
        return chosen, text

    def draw_icon(canvas, x, y, size, kind, color, hole):
        """Square marks, as in the CPULD style; the shape carries the meaning as
        well as the colour: filled square = fine, triangle = out of range,
        crossed square = no data, hollow square = not connected."""
        s = size
        if kind == "good":
            canvas.create_rectangle(x, y, x + s, y + s, fill=color, outline=color)
        elif kind == "warning":
            canvas.create_polygon(x + s / 2, y, x + s, y + s, x, y + s, fill=color, outline=color)
        elif kind == "idle":
            w = max(2, s / 6)
            canvas.create_rectangle(x + w / 2, y + w / 2, x + s - w / 2, y + s - w / 2,
                                    outline=color, width=w)
        else:
            canvas.create_rectangle(x, y, x + s, y + s, fill=color, outline=color)
            m, w = s * 0.27, max(2, s / 7)
            canvas.create_line(x + m, y + m, x + s - m, y + s - m, fill=hole, width=w)
            canvas.create_line(x + s - m, y + m, x + m, y + s - m, fill=hole, width=w)

    def flat_button(parent, text, command, bg, fg, border, hover, px=15):
        """A square, outlined button that looks the same on Windows and macOS."""
        button = tk.Label(parent, text=text, bg=bg, fg=fg, font=font(S(px)), padx=S(16),
                          pady=S(8), cursor="hand2", highlightthickness=1,
                          highlightbackground=border, highlightcolor=border)
        button.bind("<Button-1>", lambda _e: command())
        button.bind("<Enter>", lambda _e: button.config(bg=hover))
        button.bind("<Leave>", lambda _e: button.config(bg=bg))
        return button

    # ---- header: the maroon band ------------------------------------------
    header = tk.Frame(root, bg=MAROON)
    header.pack(fill="x")
    inner = tk.Frame(header, bg=MAROON)
    inner.pack(fill="x", padx=S(32), pady=S(14))
    names = tk.Frame(inner, bg=MAROON)
    names.pack(side="left", fill="y")
    full_title = str(config.get("title", "Lab Environment Monitor"))
    lab, _sep, program = full_title.rpartition(" - ")
    if lab:                            # "Lab Environment Monitor - Lab 1": the lab leads
        lab, program = program, lab
    else:
        lab, program = full_title, ""
    title_row = tk.Frame(names, bg=MAROON)
    title_row.pack(anchor="w")
    tk.Label(title_row, text=lab, bg=MAROON, fg=WHITE, font=font(S(30), True)).pack(side="left")
    if program:
        tk.Label(title_row, text=f"|   {program}", bg=MAROON, fg=WHITE,
                 font=font(S(18))).pack(side="left", padx=(S(14), 0), pady=(S(6), 0))
    where = "DEMO: SIMULATED DATA" if demo else pc_name().upper()
    tk.Label(names, text=f"CENTER FOR PACKAGING AND UNIT LOAD DESIGN{SEP}VIRGINIA TECH{SEP}{where}",
             bg=MAROON, fg=ON_MAROON_MUTED, font=font(S(11))).pack(anchor="w")

    def open_settings(_event=None) -> None:
        open_settings_window(root, config, config_path, demo, saved)

    def switch_theme() -> None:
        state["result"] = "retheme"
        root.after(10, close_window)     # after this click has finished being handled

    settings_button = flat_button(inner, "Settings", open_settings, MAROON, WHITE,
                                  ON_MAROON_MUTED, MAROON_DARK)
    settings_button.pack(side="right", padx=(S(10), 0))
    theme_button = flat_button(inner, "Dark" if C is THEMES["light"] else "Light",
                               switch_theme, MAROON, WHITE, ON_MAROON_MUTED, MAROON_DARK)
    theme_button.pack(side="right", padx=(S(10), 0))
    clock_box = tk.Frame(inner, bg=MAROON)
    clock_box.pack(side="right", padx=(S(24), S(14)))
    clock = tk.Label(clock_box, text="", bg=MAROON, fg=WHITE, font=font(S(30), True))
    clock.pack(anchor="e")
    date_label = tk.Label(clock_box, text="", bg=MAROON, fg=ON_MAROON_MUTED, font=font(S(13)))
    date_label.pack(anchor="e")
    pill = tk.Canvas(inner, height=S(48), width=S(320), bg=MAROON, highlightthickness=0)
    pill.pack(side="right")
    tk.Frame(root, bg=BURNT_ORANGE, height=S(2)).pack(fill="x")

    notice_text = str(config.get("notice") or "").strip()
    if notice_text:
        notice = tk.Frame(root, bg=C["tile"])
        notice.pack(fill="x", padx=S(32), pady=(S(20), 0))
        tk.Frame(notice, bg=BURNT_ORANGE, width=S(8), height=S(8)).pack(
            side="left", padx=(S(18), 0))
        notice_label = tk.Label(notice, text=notice_text, bg=C["tile"], fg=C["ink"],
                                font=font(S(19)), anchor="w", justify="left", padx=S(14),
                                pady=S(12))
        notice_label.pack(side="left", fill="x", expand=True)
        notice.bind("<Configure>", lambda e: notice_label.config(
            wraplength=max(S(200), e.width - S(70))))

    # ---- footer: a dashed detail line, then what is being saved -----------
    footer = tk.Frame(root, bg=C["bg"])
    footer.pack(side="bottom", fill="x", padx=S(32), pady=(0, S(12)))
    rule = tk.Canvas(footer, height=S(2), bg=C["bg"], highlightthickness=0)
    rule.pack(fill="x", pady=(0, S(10)))
    rule.bind("<Configure>", lambda e: (rule.delete("all"), rule.create_line(
        0, 1, e.width, 1, fill=C["line"], dash=(S(5), S(4)))))
    tk.Frame(footer, bg=BURNT_ORANGE, width=S(6), height=S(6)).pack(side="left", padx=(0, S(10)))
    save_label = tk.Label(footer, text="", bg=C["bg"], fg=C["muted"], font=font(S(13)))
    save_label.pack(side="left")
    hint_label = tk.Label(footer, text="", bg=C["bg"], fg=C["muted"], font=font(S(13)))
    hint_label.pack(side="right")

    body = tk.Frame(root, bg=C["bg"])
    body.pack(fill="both", expand=True, padx=S(20), pady=(S(12), 0))

    # ---- overview: one tile per point --------------------------------------
    overview = tk.Frame(body, bg=C["bg"])
    count = len(points)
    columns = {1: 1, 2: 2, 3: 3, 4: 2}.get(count, 3 if count <= 6 else 4)
    rows = max(1, math.ceil(count / columns))
    tiles = []

    def hover_tile(index: Optional[int]) -> None:
        previous, state["hover_tile"] = state["hover_tile"], index
        for i in {previous, index} - {None}:
            draw_tile(i)

    for index in range(count):
        tile = tk.Canvas(overview, bg=C["bg"], highlightthickness=0, cursor="hand2")
        tile.grid(row=index // columns, column=index % columns, sticky="nsew",
                  padx=S(12), pady=S(12))
        tile.bind("<Button-1>", lambda _e, i=index: show_detail(i))
        tile.bind("<Configure>", lambda _e, i=index: draw_tile(i))
        tile.bind("<Enter>", lambda _e, i=index: hover_tile(i))
        tile.bind("<Leave>", lambda _e: hover_tile(None))
        tiles.append(tile)
    for column in range(columns):
        overview.columnconfigure(column, weight=1, uniform="col")
    for row in range(rows):
        overview.rowconfigure(row, weight=1, uniform="row")
    if not points:
        tk.Label(overview, text="No measurement points yet.\nOpen Settings to add one.",
                 bg=C["bg"], fg=C["muted"], font=font(S(24))).grid(row=0, column=0, pady=S(120))
        overview.columnconfigure(0, weight=1)

    def quantities_for(point: dict) -> list[str]:
        """Temperature always; humidity when the device has reported it, or
        before the first reading when the kind of device measures it."""
        name = point["name"]
        if store.latest(name, "relative_humidity") is not None:
            return ["temperature", "relative_humidity"]
        if store.latest(name, "temperature") is None and (
                point.get("driver") in NETWORK_DRIVERS
                or "relative_humidity" in (point.get("demo") or {})):
            return ["temperature", "relative_humidity"]
        return ["temperature"]

    def band_note(point: dict, quantity: str) -> str:
        spec = (point.get("targets") or {}).get(quantity)
        if spec:
            return f"target {float(spec['target']):g} ± {float(spec['tolerance']):g}"
        setpoint = store.latest(point["name"], quantity + "_setpoint")
        if setpoint is None:
            return ""
        tol = (point.get("tolerances") or {}).get(quantity)
        return f"set {setpoint[1]:g}" + (f" ± {float(tol):g}" if tol is not None else "")

    def quantity_outside(point: dict, quantity: str) -> bool:
        band = target_band(point, store, quantity)
        current = store.latest(point["name"], quantity)
        return bool(band and band[1] is not None and current
                    and abs(current[1] - band[0]) > band[1])

    def draw_spark(canvas, x0, y0, x1, y1, point, quantity, label_px, faded, short=False):
        now = time.time()
        since = now - tile_hours * 3600
        times, values = store.get(point["name"], quantity, since)
        segments = band_segments(point, store, quantity, since, now)
        unit = UNIT_SHORT[quantity]
        label_font = font(label_px)
        if times:
            low_v, high_v = min(values), max(values)
            dec = point_decimals(point) if quantity == "temperature" else 1
            label = (f"Last {tile_hours:g} h:  " if short else
                     f"{QUANTITY_NAME[quantity]}, last {tile_hours:g} h:  ") + \
                f"{low_v:.{dec}f} to {high_v:.{dec}f} {unit}"
        else:
            label = f"{'' if short else QUANTITY_NAME[quantity] + ': '}no readings in {tile_hours:g} h"
        canvas.create_text(x0, y0, text=label, font=label_font, fill=C["muted"], anchor="nw")
        y0 += label_font.metrics("linespace") + S(4)
        if y1 - y0 < 12:
            return
        canvas.create_line(x0, y1, x1, y1, fill=C["line"])
        bounds = list(values) + [s[2] for s in segments] + [s[3] for s in segments]
        if not bounds:
            return
        low, high = min(bounds), max(bounds)
        pad = max((MIN_SPAN[quantity] - (high - low)) / 2.0, (high - low) * 0.12, 0.1)
        low, high = low - pad, high + pad

        def X(epoch):
            return x0 + (epoch - since) / (now - since) * (x1 - x0)

        def Y(value):
            return y1 - (value - low) / (high - low) * (y1 - y0)

        for start, end, band_low, band_high in segments:
            canvas.create_rectangle(X(max(start, since)), Y(band_high), X(end), Y(band_low),
                                    fill=C["band"], outline="")
        if not times:
            return
        step = max(1, len(times) // max(1, int(x1 - x0)))
        gap = max(3 * float(point.get("interval_s", 30)), 90.0) * step
        line, previous = [], None
        color = C["faded"] if faded else SERIES[quantity]
        width = max(2, S(2))
        for epoch, value in zip(times[::step], values[::step]):
            if previous is not None and epoch - previous > gap:
                if len(line) >= 4:
                    canvas.create_line(*line, fill=color, width=width, joinstyle="round")
                line = []
            line += [X(epoch), Y(value)]
            previous = epoch
        line += [X(times[-1]), Y(values[-1])]
        if len(line) >= 4:
            canvas.create_line(*line, fill=color, width=width, joinstyle="round")
        lx, ly, r = X(times[-1]), Y(values[-1]), S(4)
        canvas.create_rectangle(lx - r, ly - r, lx + r, ly + r, fill=color, outline=C["tile"],
                                width=max(1, S(2)))

    def draw_tile(index: int) -> None:
        canvas = tiles[index]
        W, H = canvas.winfo_width(), canvas.winfo_height()
        if W < 80 or H < 80:
            return
        canvas.delete("all")
        point = points[index]
        name = point["name"]
        kind, _icon, label = statuses[index]
        alert = kind in ("warning", "critical")
        idle = kind == "idle"
        stale = kind in ("critical", "idle")
        pad = max(S(16), int(min(W, H) * 0.06))

        # square tile; a point that is not plugged in is only an outline
        if idle:
            canvas.create_rectangle(1, 1, W - 1, H - 1, fill=C["bg"], outline=C["faded"],
                                    dash=(S(5), S(4)))
        else:
            canvas.create_rectangle(0, 0, W, H, fill=C["tile"], outline="")
        if state["hover_tile"] == index:
            w = S(2)
            canvas.create_rectangle(w / 2, w / 2, W - w / 2, H - w / 2, outline=BURNT_ORANGE,
                                    width=w)

        # status strip: filled only when something is wrong
        band_h = max(S(34), int(H * 0.11))
        if alert:
            canvas.create_rectangle(0, 0, W, band_h, fill=STATUS_FILL[kind], outline="")
            ink = ON_STATUS[kind]
        else:
            if not idle:
                canvas.create_line(0, band_h, W, band_h, fill=C["line"])
            ink = C["muted"]
        icon = max(S(9), int(band_h * 0.3))
        draw_icon(canvas, pad, (band_h - icon) / 2, icon, kind,
                  ink if alert else (C["ink"] if kind == "good" else C["muted"]),
                  hole=STATUS_FILL.get(kind, C["tile"]))
        share = state["shares"].get(name)
        right = f"In range {share * 100:.0f}% of {tile_hours:g} h" if share is not None else ""
        strip_px = max(S(12), min(int(band_h * 0.36), S(19)))
        right_font = font(strip_px)
        right_w = right_font.measure(right) + S(16) if right else 0
        if right:
            canvas.create_text(W - pad, band_h / 2, text=right, font=right_font, fill=ink,
                               anchor="e")
        head_font, head = fit(status_headline(kind, label), strip_px, True,
                              W - 2 * pad - icon - S(12) - right_w)
        canvas.create_text(pad + icon + S(12), band_h / 2, text=head, font=head_font,
                           fill=ink, anchor="w")

        # name and what is going on
        y = band_h + pad * 0.75
        name_px = max(S(16), min(int(H * 0.075), S(40)))
        name_font, name_text = fit(name, name_px, True, W - 2 * pad)
        canvas.create_text(pad, y, text=name_text, font=name_font,
                           fill=C["muted"] if idle else C["heading"], anchor="nw")
        y += name_font.metrics("linespace")
        activity = describe_activity(point, pollers[index].info)
        if activity:
            act_font, act_text = fit(activity, name_px * 0.6, False, W - 2 * pad)
            canvas.create_text(pad, y + S(2), text=act_text, font=act_font, fill=C["muted"],
                               anchor="nw")
            y += act_font.metrics("linespace") + S(2)

        footer_h = max(S(22), int(H * 0.07))
        sparks = H >= S(250)
        spark_h = int(H * (0.3 if H >= S(330) else 0.26)) if sparks else 0
        values_top = y + pad * 0.5
        values_bottom = H - pad * 0.6 - footer_h - spark_h - (pad * 0.4 if sparks else 0)

        # big numbers
        shown = quantities_for(point)
        column_w = (W - 2 * pad) / len(shown)
        caption_px = max(S(12), min(int(H * 0.04), S(20)))
        caption_font = font(caption_px)
        latest_temp = store.latest(name, "temperature")
        side_by_side = False
        if latest_temp is None:
            message = "--" if idle else "No reading"
            detail = ("Plug it in to read it" if idle
                      else pollers[index].last_error or "waiting for the first reading")
            big_font, message = fit(message, min(values_bottom - values_top, H * 0.16) * 0.8,
                                    True, W - 2 * pad)
            canvas.create_text(pad, values_top, text=message, font=big_font, fill=C["faded"],
                               anchor="nw")
            if detail:
                detail = detail[0].upper() + detail[1:]
                d_font, detail = fit(detail, caption_px, False, W - 2 * pad)
                canvas.create_text(pad, values_top + big_font.metrics("linespace"),
                                   text=detail, font=d_font, fill=C["muted"], anchor="nw")
        else:
            texts = []
            for quantity in shown:
                latest = store.latest(name, quantity)
                dec = point_decimals(point) if quantity == "temperature" else 1
                texts.append(f"{latest[1]:.{dec}f}" if latest else "--")
            cap_h = caption_font.metrics("linespace")
            space = max(24, values_bottom - values_top)

            def largest(px: float, width: float) -> float:
                """Largest number size up to px that fits every value in the width."""
                while px > 18 and any(
                        font(px, True).measure(t) + font(px * 0.4).measure(UNIT_SHORT[q])
                        + 10 > width - 12 for t, q in zip(texts, shown)):
                    px *= 0.94
                return px

            # numbers side by side, or one above the other when that lets them be bigger
            side_px = largest(min((space - cap_h) * 1.15, H * 0.24), column_w)
            places = [(pad + n * column_w, values_top, column_w) for n in range(len(shown))]
            value_px = side_px
            if len(shown) == 2:
                row_h = space / 2
                stacked_px = largest(min((row_h - cap_h) * 1.1, H * 0.2), W - 2 * pad)
                if stacked_px >= side_px:
                    value_px = stacked_px
                    places = [(pad, values_top + n * row_h, W - 2 * pad) for n in range(2)]
            side_by_side = len(places) == 2 and places[0][1] == places[1][1]
            value_font, unit_font = font(value_px, True), font(value_px * 0.4)
            ascent = value_font.metrics("ascent")
            captions = []
            for quantity in shown:
                note = band_note(point, quantity)
                captions.append(QUANTITY_NAME[quantity] + (f"{SEP}{note}" if note else ""))
            cap_px = caption_px          # one caption size for every number on the tile
            while cap_px > 11 and any(font(cap_px, True).measure(c) + caption_px * 1.8 > w - 12
                                      for c, (_x, _y, w) in zip(captions, places)):
                cap_px -= 1
            for (x, top, width), quantity, text, caption in zip(places, shown, texts, captions):
                fill = C["faded"] if stale else C["ink"]
                y0 = top - value_px * 0.12
                canvas.create_text(x, y0, text=text, font=value_font, fill=fill, anchor="nw")
                canvas.create_text(x + value_font.measure(text) + S(6),
                                   y0 + ascent - unit_font.metrics("ascent"),
                                   text=UNIT_SHORT[quantity], font=unit_font,
                                   fill=C["faded"] if stale else C["muted"], anchor="nw")
                cy = y0 + value_font.metrics("linespace") * 0.92
                cx = x
                outside = quantity_outside(point, quantity) and not stale
                if outside:
                    tri = caption_px * 0.85
                    draw_icon(canvas, cx, cy + (cap_h - tri) / 2, tri, "warning",
                              C["warn_mark"], C["tile"])
                    cx += tri + S(8)
                c_font, caption = fit(caption, cap_px, outside, width - (cx - x) - 12)
                canvas.create_text(cx, cy, text=caption, font=c_font,
                                   fill=C["ink"] if outside else C["muted"], anchor="nw")

        # trend lines for the last hours, with the allowed band shaded
        with_data = [q for q in shown if store.get(name, q, time.time() - tile_hours * 3600)[0]]
        if sparks and with_data:
            spark_quantities = with_data
            top = H - pad * 0.6 - footer_h - spark_h
            label_px = max(S(11), min(int(H * 0.032), S(16)))
            if side_by_side and spark_quantities == shown:
                # each trend under its own number
                for n, quantity in enumerate(shown):
                    x0 = pad + n * column_w
                    draw_spark(canvas, x0, top, x0 + column_w - S(24), H - pad * 0.6 - footer_h - 4,
                               point, quantity, label_px, stale, short=True)
            else:
                gap = pad * 0.5
                each = (spark_h - gap * (len(spark_quantities) - 1)) / len(spark_quantities)
                for n, quantity in enumerate(spark_quantities):
                    y0 = top + n * (each + gap)
                    draw_spark(canvas, pad, y0, W - pad, y0 + each - 4, point, quantity,
                               label_px, stale)

        # footer: freshness and the device
        foot_font = font(max(S(12), min(int(H * 0.034), S(17))))
        fy = H - pad * 0.6 - footer_h / 2
        left_parts = []
        if latest_temp is not None:
            left_parts.append(f"Updated {ago(latest_temp[0])}")
        if point.get("device"):
            left_parts.append(point["device"])
        foot_px = -int(foot_font.cget("size"))
        room = W - 2 * pad
        while len(left_parts) > 1 and foot_font.measure(SEP.join(left_parts)) > room:
            left_parts.pop()          # drop the device name before cutting text short
        left_font, left = fit(SEP.join(left_parts), foot_px, False, room, min_px=foot_px)
        canvas.create_text(pad, fy, text=left, font=left_font, fill=C["muted"], anchor="w")

    def draw_pill() -> None:
        """Overall state in the maroon band: a filled block only when something is wrong."""
        kind, text, extra = overall_summary([s[0] for s in statuses])
        pill.delete("all")
        text_font, extra_font = font(S(19), True), font(S(15))
        h, icon = S(46), S(16)
        filled = kind in STATUS_FILL
        ink = ON_STATUS[kind] if filled else WHITE
        w = S(16) + icon + S(12) + text_font.measure(text) + S(18)
        extra_w = extra_font.measure(extra) + S(18) if extra else 0
        pill.config(width=w + extra_w, height=h)
        if filled:
            pill.create_rectangle(0, 0, w, h, fill=STATUS_FILL[kind], outline="")
        draw_icon(pill, S(16), (h - icon) / 2, icon, kind, ink, STATUS_FILL.get(kind, MAROON))
        pill.create_text(S(16) + icon + S(12), h / 2, text=text, font=text_font, fill=ink,
                         anchor="w")
        if extra:
            pill.create_text(w + S(16), h / 2, text=extra, font=extra_font,
                             fill=ON_MAROON_MUTED, anchor="w")

    # ---- detail: the full chart for one point ------------------------------
    detail = tk.Frame(body, bg=C["bg"])
    detail_top = tk.Frame(detail, bg=C["bg"])
    detail_top.pack(fill="x", padx=S(12), pady=(S(8), 0))
    back_button = flat_button(detail_top, "‹   All points", lambda: show_overview(), C["bg"],
                              C["ink"], C["line"], C["press"])
    back_button.pack(side="left", anchor="n", pady=(S(4), 0))
    corner = tk.Canvas(detail_top, width=S(26), height=S(26), bg=C["bg"], highlightthickness=0)
    corner.pack(side="left", anchor="n", padx=(S(24), 0))
    corner.create_line(1, S(26), 1, 1, S(26), 1, fill=BURNT_ORANGE, width=S(2))
    title_col = tk.Frame(detail_top, bg=C["bg"])
    title_col.pack(side="left", fill="x", expand=True, pady=(S(6), 0))
    title_line = tk.Frame(title_col, bg=C["bg"])
    title_line.pack(anchor="w")
    detail_name = tk.Label(title_line, text="", bg=C["bg"], fg=C["heading"], font=font(S(30), True))
    detail_name.pack(side="left")
    detail_status = tk.Canvas(title_line, height=S(30), width=S(300), bg=C["bg"],
                              highlightthickness=0)
    detail_status.pack(side="left", padx=(S(16), 0))
    detail_activity = tk.Label(title_col, text="", bg=C["bg"], fg=C["muted"], font=font(S(15)),
                               anchor="w")
    detail_activity.pack(anchor="w", pady=(S(2), 0))
    detail_values = tk.Canvas(detail_top, height=S(52), width=S(300), bg=C["bg"],
                              highlightthickness=0)
    detail_values.pack(side="right", anchor="n")

    controls = tk.Frame(detail, bg=C["bg"])
    controls.pack(fill="x", padx=S(12), pady=(S(18), S(6)))
    segments_box = tk.Frame(controls, bg=C["line"], padx=1, pady=1)
    segments_box.pack(side="left")
    buttons = {}

    def set_hours(hours: int) -> None:
        state["hours"] = hours
        state["dirty"] = True
        refresh()

    for hours in (1, 24, 48):
        # labels rather than native buttons, so the selected one looks the same everywhere
        button = tk.Label(segments_box, text=f"{hours} h", font=font(S(15)), padx=S(20),
                          pady=S(8), cursor="hand2")
        button.bind("<Button-1>", lambda _e, h=hours: set_hours(h))
        button.pack(side="left", padx=(0, 1) if hours != 48 else 0)
        buttons[hours] = button
    readout = tk.Frame(controls, bg=C["bg"])
    readout.pack(side="right")
    readout_parts = []
    readout_time = tk.Label(readout, text="", bg=C["bg"], fg=C["muted"], font=font(S(15)))
    readout_time.pack(side="left")
    for quantity in QUANTITIES:
        mark = tk.Frame(readout, bg=SERIES[quantity], width=S(10), height=S(10))
        value = tk.Label(readout, text="", bg=C["bg"], fg=C["ink"], font=font(S(15)))
        readout_parts.append((quantity, mark, value))
    readout_idle = f"Point at the chart to read a value{SEP}arrow keys: other points{SEP}Esc: back"

    def set_readout(when: Optional[datetime], values: dict) -> None:
        for _q, mark, value in readout_parts:
            mark.pack_forget()
            value.pack_forget()
        if when is None:
            readout_time.config(text=readout_idle)
            return
        readout_time.config(text=f"{when:%a %H:%M}" + ("" if values else "     no reading"))
        for quantity, mark, value in readout_parts:
            if quantity in values:
                mark.pack(side="left", padx=(S(18), S(6)))
                value.config(text=values[quantity])
                value.pack(side="left")

    chart_frame = tk.Frame(detail, bg=C["bg"])
    chart_frame.pack(fill="both", expand=True)
    figure = Figure(figsize=(10, 5), dpi=96 * ui, facecolor=C["bg"])
    axes = {"temperature": figure.add_subplot(2, 1, 1)}
    axes["relative_humidity"] = figure.add_subplot(2, 1, 2, sharex=axes["temperature"])
    canvas = FigureCanvasTkAgg(figure, master=chart_frame)
    canvas.get_tk_widget().configure(bg=C["bg"], highlightthickness=0)
    canvas.get_tk_widget().pack(fill="both", expand=True)

    def fit_chart(event=None) -> None:
        w = max(200, (event.width if event else canvas.get_tk_widget().winfo_width()))
        h = max(200, (event.height if event else canvas.get_tk_widget().winfo_height()))
        figure.subplots_adjust(left=S(64) / w, right=1 - S(82) / w, top=1 - S(34) / h,
                               bottom=S(34) / h, hspace=S(78) / (h / 2))
        canvas.draw_idle()

    canvas.get_tk_widget().bind("<Configure>", fit_chart, add="+")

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
        state["hover_lines"], state["hover_dots"] = [], {}
        font_props = {"family": chart_family}
        for quantity, axis in axes.items():
            axis.clear()
            axis.set_facecolor(C["bg"])
            times, values = store.get(point["name"], quantity, since)
            color = SERIES[quantity]
            low_high = []
            note = ""
            for start, end, band_low, band_high in band_segments(point, store, quantity, since, now):
                axis.fill_between([datetime.fromtimestamp(start), datetime.fromtimestamp(end)],
                                  [band_low, band_low], [band_high, band_high],
                                  color=C["band"], lw=0, zorder=0)
                low_high += [band_low, band_high]
            spec = (point.get("targets") or {}).get(quantity)
            dashes = (0, (5, 4))
            if spec:
                target, tol = float(spec["target"]), float(spec["tolerance"])
                axis.axhline(target, color=C["setpoint"], lw=1, ls=dashes, zorder=1)
                note = f"Target {target:g} ± {tol:g}, shaded"
            else:
                sp_times, sp_values = store.get(point["name"], quantity + "_setpoint", since)
                if sp_times:
                    sp_x, sp_y = with_gaps(sp_times, sp_values, interval)
                    sp_x.append(datetime.fromtimestamp(now))
                    sp_y.append(sp_y[-1])
                    axis.plot(sp_x, sp_y, color=C["setpoint"], lw=1, ls=dashes,
                              drawstyle="steps-post", zorder=1)
                    low_high += [min(sp_values), max(sp_values)]
                    tol = (point.get("tolerances") or {}).get(quantity)
                    note = f"Setpoint {sp_values[-1]:g}" + (
                        f" ± {float(tol):g}, shaded" if tol is not None else ", dashed")
            dec = point_decimals(point) if quantity == "temperature" else 1
            if times:
                xs, ys = with_gaps(times, values, interval)
                axis.plot(xs, ys, color=color, lw=2.2, solid_capstyle="round",
                          solid_joinstyle="round", zorder=3)
                axis.annotate(f"{values[-1]:.{dec}f}", (xs[-1], ys[-1]), xytext=(10, 0),
                              textcoords="offset points", va="center", ha="left",
                              fontsize=11, fontweight="bold", color=WHITE,
                              annotation_clip=False, fontfamily=chart_family,
                              bbox={"boxstyle": "square,pad=0.35", "fc": color, "ec": "none"})
                low_high += [min(values), max(values)]
            else:
                empty = "No readings in this period"
                if quantity == "relative_humidity" and store.latest(point["name"], quantity) is None \
                        and store.latest(point["name"], "temperature") is not None:
                    empty = "This probe measures temperature only"
                axis.text(0.5, 0.5, empty, transform=axis.transAxes, ha="center", va="center",
                          color=C["muted"], fontsize=13, **font_props)
            if low_high:
                low, high = min(low_high), max(low_high)
                pad = max((MIN_SPAN[quantity] - (high - low)) / 2.0, (high - low) * 0.15, 0.2)
                axis.set_ylim(low - pad, high + pad)
            axis.set_xlim(datetime.fromtimestamp(since), datetime.fromtimestamp(now))
            axis.set_title(f"{CHART_TITLE[quantity]}  {UNIT_SHORT[quantity]}", loc="left",
                           fontsize=13, color=C["ink"], fontweight="bold", pad=10, **font_props)
            axis.set_title(note, loc="right", fontsize=11, color=C["muted"], pad=10, **font_props)
            axis.grid(axis="y", color=C["grid"], lw=1)
            axis.set_axisbelow(True)
            for side in ("top", "right", "left"):
                axis.spines[side].set_visible(False)
            axis.spines["bottom"].set_color(C["line"])
            axis.tick_params(colors=C["muted"], labelsize=10.5, length=0, pad=6)
            for label in axis.get_xticklabels() + axis.get_yticklabels():
                label.set_fontfamily(chart_family)
            locator = mdates.AutoDateLocator(minticks=5, maxticks=9)
            axis.xaxis.set_major_locator(locator)
            axis.xaxis.set_major_formatter(mdates.ConciseDateFormatter(locator, show_offset=False))
            line = axis.axvline(datetime.fromtimestamp(now), color=C["hover"], lw=1,
                                visible=False, zorder=4)
            dot, = axis.plot([], [], marker="s", ms=7, color=C["bg"], markeredgecolor=color,
                             markeredgewidth=2, visible=False, zorder=5)
            state["hover_lines"].append(line)
            state["hover_dots"][quantity] = dot
        # the time axis is shared: label it once, under the lower chart
        axes["temperature"].tick_params(labelbottom=False)
        canvas.draw_idle()
        state["dirty"] = False
        state["last_draw"] = now

    def refresh_detail_header() -> None:
        index = state["selected"]
        point = points[index]
        kind, _icon, label = statuses[index]
        detail_name.config(text=point["name"])
        detail_status.delete("all")
        head_font = font(S(13), True)
        head = status_headline(kind, label)
        icon, h = S(11), S(30)
        width = S(12) + icon + S(10) + head_font.measure(head) + S(12)
        detail_status.config(width=width, height=h)
        if kind in STATUS_FILL:
            detail_status.create_rectangle(0, 0, width, h, fill=STATUS_FILL[kind], outline="")
            ink = ON_STATUS[kind]
        else:
            ink = C["muted"]
        draw_icon(detail_status, S(12), (h - icon) / 2, icon, kind,
                  ink if kind in STATUS_FILL else (C["ink"] if kind == "good" else C["muted"]),
                  STATUS_FILL.get(kind, C["bg"]))
        detail_status.create_text(S(12) + icon + S(10), h / 2, text=head, font=head_font,
                                  fill=ink, anchor="w")
        # current values: big number, small unit
        detail_values.delete("all")
        stale = kind in ("critical", "idle")
        big, small = font(S(38), True), font(S(17))
        x = 0
        items = []
        for quantity in QUANTITIES:
            latest = store.latest(point["name"], quantity)
            if latest:
                dec = point_decimals(point) if quantity == "temperature" else 1
                items.append((f"{latest[1]:.{dec}f}", UNIT_SHORT[quantity]))
        total = sum(big.measure(n) + S(6) + small.measure(u) for n, u in items) \
            + S(32) * max(0, len(items) - 1)
        detail_values.config(width=max(1, total))
        base = big.metrics("ascent") + S(4)
        for number, unit in items:
            detail_values.create_text(x, base, text=number, font=big, anchor="sw",
                                      fill=C["faded"] if stale else C["ink"])
            x += big.measure(number) + S(6)
            detail_values.create_text(x, base - S(3), text=unit, font=small, anchor="sw",
                                      fill=C["muted"])
            x += small.measure(unit) + S(32)
        activity = describe_activity(point, pollers[index].info)
        extra = [activity] if activity else []
        if point.get("device"):
            extra.append(point["device"])
        latest = store.latest(point["name"], "temperature")
        if latest:
            extra.append(f"updated {ago(latest[0])}")
        detail_activity.config(text=SEP.join(extra))
        for hours, button in buttons.items():
            active = hours == state["hours"]
            button.config(bg=MAROON if active else C["bg"], fg=WHITE if active else C["ink"],
                          font=font(S(15), active))

    def on_move(event) -> None:
        lines = state.get("hover_lines", [])
        dots = state.get("hover_dots", {})
        if event.inaxes is None or event.xdata is None:
            for artist in lines + list(dots.values()):
                artist.set_visible(False)
            set_readout(None, {})
            canvas.draw_idle()
            return
        point = points[state["selected"]]
        when = mdates.num2date(event.xdata).replace(tzinfo=None)
        epoch = when.timestamp()
        found = {}
        for quantity in QUANTITIES:
            times, values = store.get(point["name"], quantity, 0)
            dot = dots.get(quantity)
            if dot is not None:
                dot.set_visible(False)
            if not times:
                continue
            i = min(max(bisect_left(times, epoch), 0), len(times) - 1)
            if i > 0 and abs(times[i - 1] - epoch) < abs(times[i] - epoch):
                i -= 1
            if abs(times[i] - epoch) <= 600:
                dec = point_decimals(point) if quantity == "temperature" else 1
                found[quantity] = f"{values[i]:.{dec}f} {UNIT_SHORT[quantity]}"
                if dot is not None:
                    dot.set_data([datetime.fromtimestamp(times[i])], [values[i]])
                    dot.set_visible(True)
        for line in lines:
            line.set_xdata([when, when])
            line.set_visible(True)
        set_readout(when, found)
        canvas.draw_idle()

    class _Away:
        inaxes = None
        xdata = None

    canvas.mpl_connect("motion_notify_event", on_move)
    canvas.mpl_connect("figure_leave_event", lambda _e: on_move(_Away()))

    # ---- switching views ---------------------------------------------------
    def show_overview() -> None:
        state["view"] = "overview"
        detail.pack_forget()
        overview.pack(fill="both", expand=True)
        hint_label.config(text=f"v{__version__}{SEP}click a tile for its chart{SEP}F11 full screen")
        refresh()

    def show_detail(index: int) -> None:
        if not points:
            return
        state["view"] = "detail"
        state["selected"] = index % len(points)
        state["dirty"] = True
        overview.pack_forget()
        detail.pack(fill="both", expand=True)
        set_readout(None, {})
        hint_label.config(text=f"v{__version__}{SEP}F11 full screen")
        refresh()

    def on_escape(_event=None) -> None:
        if state["view"] == "detail":
            show_overview()
        else:
            root.attributes("-fullscreen", False)

    def step_point(delta: int) -> None:
        if state["view"] == "detail":
            show_detail(state["selected"] + delta)

    root.bind("<Escape>", on_escape)
    root.bind("<Left>", lambda _e: step_point(-1))
    root.bind("<Right>", lambda _e: step_point(1))

    def touched(_event=None) -> None:
        state["last_input"] = time.time()

    for sequence in ("<Motion>", "<Button>", "<Key>"):
        root.bind_all(sequence, touched, add="+")

    # ---- settings ----------------------------------------------------------
    def close_window() -> None:
        """Cancel pending timers first, so none fires after the window is gone."""
        try:
            for job in root.tk.splitlist(root.tk.call("after", "info")):
                root.after_cancel(job)
        except Exception:
            pass
        root.destroy()

    def saved() -> None:
        state["result"] = "restart"
        close_window()

    # ---- updating ----------------------------------------------------------
    def refresh() -> None:
        statuses[:] = [point_status(p, store, pollers[i].last_error) for i, p in enumerate(points)]
        if time.time() - state["shares_at"] > 30:
            state["shares"] = {p["name"]: in_range_share(p, store, tile_hours) for p in points}
            state["shares_at"] = time.time()
        draw_pill()
        if state["view"] == "overview":
            for index in range(len(tiles)):
                draw_tile(index)
        else:
            refresh_detail_header()
            if state["dirty"] or time.time() - state["last_draw"] > 60:
                draw_chart()

    def tick() -> None:
        try:
            while True:
                _kind, name = events.get_nowait()
                if points and name == points[state["selected"]]["name"]:
                    state["dirty"] = True
        except queue.Empty:
            pass
        now = datetime.now()
        clock.config(text=f"{now:%H:%M}")
        date_label.config(text=f"{now:%a} {now.day} {now:%b}")
        if demo:
            save_label.config(text="Demo: nothing is saved")
        elif syncer is not None:
            save_label.config(text=f"Saving on this PC{SEP}{syncer.status}")
        else:
            save_label.config(text=f'Saving on this PC, in the "{store.data_dir.name}" folder')
        if state["view"] == "detail" and back_after > 0 \
                and time.time() - state["last_input"] > back_after:
            show_overview()
        else:
            refresh()
        root.after(2000, tick)

    failures: list = []
    if exit_after:                    # self-test: close by itself, fail on any error
        def on_error(*exc_info) -> None:
            failures.append(exc_info)
            import traceback
            traceback.print_exception(*exc_info)
            close_window()
        root.report_callback_exception = on_error
        root.after(int(exit_after * 1000), close_window)

    show_overview()
    if start_view == "detail" and points:
        show_detail(0)
    elif start_view == "settings":
        root.after(400, open_settings)
    tick()
    root.mainloop()
    if failures:
        return "failed"
    return state["result"]


def open_settings_window(root, config: dict, config_path: Optional[Path], demo: bool,
                         on_saved) -> None:
    """A form for the settings file. Saving rewrites the file (the previous
    one is kept as .bak) and restarts the display with the new settings."""
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    win = tk.Toplevel(root)
    win.title("Settings")
    win.transient(root)
    win.geometry("980x820")
    win.minsize(860, 700)
    style = ttk.Style(win)
    if style.theme_use() == "default":
        style.theme_use("clam")
    from tkinter import font as tkfont
    muted = "#6b6b6b"
    base_font = tkfont.nametofont("TkDefaultFont")
    small = base_font.copy()
    small.configure(size=max(8, abs(int(base_font.cget("size"))) - 1))
    bold = base_font.copy()
    bold.configure(weight="bold")
    win.update_idletasks()
    x = root.winfo_rootx() + max(0, (root.winfo_width() - 980) // 2)
    y = root.winfo_rooty() + max(0, (root.winfo_height() - 820) // 2)
    win.geometry(f"980x820+{x}+{max(0, y)}")

    outer = ttk.Frame(win, padding=16)
    outer.pack(fill="both", expand=True)

    # ---- the display as a whole -------------------------------------------
    general = ttk.LabelFrame(outer, text="This display", padding=12)
    general.pack(fill="x")
    general.columnconfigure(1, weight=1)
    title_var = tk.StringVar(value=config.get("title", "Lab Environment Monitor"))
    notice_var = tk.StringVar(value=config.get("notice", ""))
    sync_var = tk.StringVar(value=config.get("sync_dir", ""))
    hours_choices = {"1 hour": 1, "24 hours": 24, "48 hours": 48}
    hours_var = tk.StringVar(value=next((k for k, v in hours_choices.items()
                                         if v == int(config.get("default_hours", 24))), "24 hours"))
    back_var = tk.StringVar(value=f"{float(config.get('overview_after_min', 3)):g}")
    full_var = tk.BooleanVar(value=bool(config.get("fullscreen", False)))
    theme_choices = {"Light": "light", "Dark (for a wall screen)": "dark"}
    theme_var = tk.StringVar(value=next(k for k, v in theme_choices.items()
                                        if v == theme_name(config)))

    def row(parent, r, label, widget, hint=""):
        ttk.Label(parent, text=label).grid(row=r, column=0, sticky="w", padx=(0, 12), pady=3)
        widget.grid(row=r, column=1, sticky="ew", pady=3)
        if hint:
            ttk.Label(parent, text=hint, foreground=muted, font=small).grid(
                row=r, column=2, sticky="w", padx=(10, 0))

    row(general, 0, "Title", ttk.Entry(general, textvariable=title_var))
    row(general, 1, "Notice on screen", ttk.Entry(general, textvariable=notice_var),
        "Empty for none")
    sync_box = ttk.Frame(general)
    ttk.Entry(sync_box, textvariable=sync_var).pack(side="left", fill="x", expand=True)

    def browse() -> None:
        chosen = filedialog.askdirectory(parent=win, title="Folder to copy the data files to")
        if chosen:
            sync_var.set(chosen)

    ttk.Button(sync_box, text="Browse…", command=browse).pack(side="left", padx=(6, 0))
    row(general, 2, "Copy data to folder", sync_box, "Empty: keep data on this PC only")
    row(general, 3, "Chart opens at", ttk.Combobox(general, textvariable=hours_var, width=12,
                                                   values=list(hours_choices), state="readonly"))
    row(general, 4, "Back to overview after", ttk.Entry(general, textvariable=back_var, width=8),
        "minutes without use (0 = never)")
    row(general, 5, "Colours", ttk.Combobox(general, textvariable=theme_var, width=24,
                                            values=list(theme_choices), state="readonly"),
        "The Light/Dark button switches until restart")
    ttk.Checkbutton(general, text="Start in full screen", variable=full_var).grid(
        row=6, column=1, sticky="w", pady=(4, 0))

    # ---- the measurement points -------------------------------------------
    frame = ttk.LabelFrame(outer, text="Measurement points", padding=12)
    frame.pack(fill="both", expand=True, pady=(12, 0))
    frame.columnconfigure(1, weight=1)
    frame.rowconfigure(0, weight=1)
    left = ttk.Frame(frame)
    left.grid(row=0, column=0, sticky="ns")
    listbox = tk.Listbox(left, width=28, height=14, exportselection=False, activestyle="none",
                         font=base_font)
    listbox.pack(fill="y", expand=True)
    list_buttons = ttk.Frame(left)
    list_buttons.pack(fill="x", pady=(8, 0))

    form_frame = ttk.Frame(frame)
    form_frame.grid(row=0, column=1, sticky="nsew", padx=(18, 0))
    form_frame.columnconfigure(1, weight=1)

    items = [{"form": form_from_point(p), "original": p} for p in config.get("points", [])]
    current = {"index": None}
    label_to_driver = {v: k for k, v in DRIVER_LABELS.items()}
    v = {key: tk.StringVar() for key in ("name", "activity", "device", "host", "port",
                                         "serial_port", "interval_s", "decimals",
                                         "target_temperature", "tol_temperature",
                                         "target_relative_humidity", "tol_relative_humidity")}
    driver_var = tk.StringVar()
    optional_var = tk.BooleanVar()

    rows_widgets: dict[str, list] = {}

    def form_row(r, key, label, widget, hint=""):
        lab = ttk.Label(form_frame, text=label)
        lab.grid(row=r, column=0, sticky="w", padx=(0, 12), pady=3)
        widget.grid(row=r, column=1, sticky="ew", pady=3)
        parts = [lab, widget]
        if hint:
            h = ttk.Label(form_frame, text=hint, foreground=muted, font=small)
            h.grid(row=r, column=2, sticky="w", padx=(10, 0))
            parts.append(h)
        rows_widgets[key] = parts

    form_row(0, "name", "Name", ttk.Entry(form_frame, textvariable=v["name"]))
    form_row(1, "activity", "What's happening", ttk.Entry(form_frame, textvariable=v["activity"]),
             "Shown on the tile")
    driver_box = ttk.Combobox(form_frame, textvariable=driver_var, state="readonly",
                              values=list(DRIVER_LABELS.values()))
    form_row(2, "driver", "Kind of device", driver_box)
    form_row(3, "device", "Description", ttk.Entry(form_frame, textvariable=v["device"]),
             "Model or serial number")
    form_row(4, "host", "Address", ttk.Entry(form_frame, textvariable=v["host"]),
             "The device's IP address")
    form_row(5, "port", "Port", ttk.Entry(form_frame, textvariable=v["port"], width=8))
    form_row(6, "serial_port", "Serial port", ttk.Entry(form_frame, textvariable=v["serial_port"]),
             '"usb" on a Mac, or COM3 etc.')
    form_row(7, "interval_s", "Read every", ttk.Entry(form_frame, textvariable=v["interval_s"],
                                                      width=8), "seconds")

    limits = ttk.Frame(form_frame)
    limits.grid(row=8, column=0, columnspan=3, sticky="ew", pady=(10, 4))
    limits_title = ttk.Label(limits, text="", font=bold)
    limits_title.grid(row=0, column=0, columnspan=6, sticky="w", pady=(0, 4))
    target_widgets = []
    for r, (quantity, word, unit) in enumerate((("temperature", "Temperature", "°C"),
                                                ("relative_humidity", "Humidity", "%")), start=1):
        ttk.Label(limits, text=word, width=13).grid(row=r, column=0, sticky="w", pady=2)
        target_entry = ttk.Entry(limits, textvariable=v["target_" + quantity], width=8)
        target_entry.grid(row=r, column=1, sticky="w")
        plus = ttk.Label(limits, text="±")
        plus.grid(row=r, column=2, padx=6)
        target_widgets += [target_entry, plus]
        ttk.Entry(limits, textvariable=v["tol_" + quantity], width=8).grid(row=r, column=3,
                                                                          sticky="w")
        ttk.Label(limits, text=unit).grid(row=r, column=4, sticky="w", padx=(6, 0))
    limits_hint = ttk.Label(limits, text="", foreground=muted, font=small)
    limits_hint.grid(row=3, column=0, columnspan=6, sticky="w", pady=(4, 0))

    ttk.Checkbutton(form_frame, variable=optional_var,
                    text='Only plugged in sometimes (shows "Not connected" instead of a fault)'
                    ).grid(row=9, column=0, columnspan=3, sticky="w", pady=(8, 2))
    form_row(10, "decimals", "Decimals shown", ttk.Spinbox(form_frame, from_=0, to=3,
                                                           textvariable=v["decimals"], width=6))
    test_row = ttk.Frame(form_frame)
    test_row.grid(row=11, column=0, columnspan=3, sticky="ew", pady=(12, 0))
    test_button = ttk.Button(test_row, text="Test reading")
    test_button.pack(side="left")
    test_result = ttk.Label(test_row, text="Reads the device once with these settings. "
                                           "It only asks for values.",
                            foreground=muted, wraplength=520)
    test_result.pack(side="left", padx=(12, 0))

    def driver_key() -> str:
        return label_to_driver.get(driver_var.get(), "quattro")

    def update_fields(*_args) -> None:
        driver = driver_key()
        for key, needed in (("host", driver in NETWORK_DRIVERS),
                            ("port", driver in NETWORK_DRIVERS),
                            ("serial_port", driver == "vaisala")):
            for widget in rows_widgets[key]:
                if needed:
                    widget.grid()
                else:
                    widget.grid_remove()
        if driver in SETPOINT_DRIVERS:
            limits_title.config(text="Allowed difference from the chamber's own setpoint")
            limits_hint.config(text="Leave empty for no in-range check.")
            for widget in target_widgets:
                widget.grid_remove()
        else:
            limits_title.config(text="Target and allowed difference")
            limits_hint.config(text="Leave both empty for no in-range check.")
            for widget in target_widgets:
                widget.grid()

    def on_driver_change(*_args) -> None:
        driver = driver_key()
        if driver in DEFAULT_PORTS and v["port"].get().strip() in ("", *map(str, DEFAULT_PORTS.values())):
            v["port"].set(str(DEFAULT_PORTS[driver]))
        update_fields()

    driver_box.bind("<<ComboboxSelected>>", on_driver_change)

    def read_form() -> dict:
        form = {key: var.get() for key, var in v.items()}
        form["driver"] = driver_key()
        form["optional"] = bool(optional_var.get())
        return form

    def write_form(form: dict) -> None:
        for key, var in v.items():
            value = form.get(key, "")
            var.set("" if value is None else str(value))
        driver_var.set(DRIVER_LABELS.get(form.get("driver", "quattro"), DRIVER_LABELS["quattro"]))
        optional_var.set(bool(form.get("optional")))
        update_fields()

    def commit() -> None:
        if current["index"] is not None and current["index"] < len(items):
            items[current["index"]]["form"] = read_form()

    def fill_list(select: Optional[int] = None) -> None:
        listbox.delete(0, "end")
        for item in items:
            listbox.insert("end", item["form"].get("name") or "(no name)")
        if select is not None and items:
            select = max(0, min(select, len(items) - 1))
            listbox.selection_clear(0, "end")
            listbox.selection_set(select)
            listbox.see(select)
            current["index"] = select
            write_form(items[select]["form"])
        set_form_state("normal" if items else "disabled")

    def set_form_state(mode: str) -> None:
        for child in form_frame.winfo_children():
            try:
                child.state(["!disabled"] if mode == "normal" else ["disabled"])
            except (AttributeError, tk.TclError):
                pass

    def on_select(_event=None) -> None:
        chosen = listbox.curselection()
        if not chosen or chosen[0] == current["index"]:
            return
        commit()
        current["index"] = chosen[0]
        write_form(items[chosen[0]]["form"])
        test_result.config(text="", foreground=muted)

    listbox.bind("<<ListboxSelect>>", on_select)

    def on_name(*_args) -> None:
        index = current["index"]
        if index is not None and index < listbox.size():
            listbox.delete(index)
            listbox.insert(index, v["name"].get() or "(no name)")
            listbox.selection_set(index)

    v["name"].trace_add("write", on_name)

    def add_point() -> None:
        commit()
        items.append({"form": form_from_point({
            "name": f"New point {len(items) + 1}", "driver": "quattro", "interval_s": 30,
            "tolerances": {"temperature": 1.0, "relative_humidity": 2.0}}), "original": {}})
        current["index"] = None
        fill_list(len(items) - 1)

    def remove_point() -> None:
        index = current["index"]
        if index is None or not items:
            return
        name = items[index]["form"].get("name", "")
        if not messagebox.askyesno("Remove point", f'Remove "{name}" from this display?\n\n'
                                   "Its data files stay on the PC.", parent=win):
            return
        del items[index]
        current["index"] = None
        fill_list(index)

    def move(delta: int) -> None:
        index = current["index"]
        if index is None or not 0 <= index + delta < len(items):
            return
        commit()
        items[index], items[index + delta] = items[index + delta], items[index]
        current["index"] = None
        fill_list(index + delta)

    for text, command in (("Add", add_point), ("Remove", remove_point),
                          ("Up", lambda: move(-1)), ("Down", lambda: move(1))):
        ttk.Button(list_buttons, text=text, command=command, width=7).pack(side="left", padx=(0, 4))

    # ---- test reading ------------------------------------------------------
    def test_reading() -> None:
        index = current["index"]
        if index is None:
            return
        try:
            point = point_from_form(read_form(), items[index]["original"])
        except ValueError as exc:
            test_result.config(text=str(exc), foreground=STATUS_COLOR["critical"])
            return
        result: dict = {}

        def work() -> None:
            try:
                result["ok"] = describe_readings(DRIVERS[point["driver"]](point))
            except Exception as exc:                      # shown to the person, never raised
                result["error"] = str(exc) or type(exc).__name__

        test_button.state(["disabled"])
        test_result.config(text="Reading…", foreground=muted)
        threading.Thread(target=work, daemon=True).start()

        def poll() -> None:
            if not win.winfo_exists():
                return
            if not result:
                win.after(200, poll)
                return
            test_button.state(["!disabled"])
            if "ok" in result:
                test_result.config(text="OK:  " + result["ok"], foreground="#0b7a1c")
            else:
                test_result.config(text="Could not read:  " + result["error"],
                                   foreground=STATUS_COLOR["critical"])

        poll()

    test_button.config(command=test_reading)

    # ---- save / cancel -----------------------------------------------------
    bottom = ttk.Frame(outer)
    bottom.pack(fill="x", pady=(14, 0))
    error_label = ttk.Label(bottom, text="", foreground=STATUS_COLOR["critical"], wraplength=560)
    error_label.pack(side="left", fill="x", expand=True)
    save_button = ttk.Button(bottom, text="Save and apply")
    save_button.pack(side="right")
    ttk.Button(bottom, text="Cancel", command=win.destroy).pack(side="right", padx=(0, 8))
    if demo or config_path is None:
        error_label.config(text="Demo: changes here are not saved.", foreground=muted)

    def save() -> None:
        commit()
        if demo or config_path is None:
            error_label.config(text="Demo: changes here are not saved.", foreground=muted)
            return
        try:
            title = title_var.get().strip()
            if not title:
                raise ValueError("The title is empty")
            back = _number(back_var.get(), "Back to overview after", 0, 240)
            new_points = []
            for index, item in enumerate(items):
                try:
                    new_points.append(point_from_form(item["form"], item["original"]))
                except ValueError:
                    current["index"] = None
                    fill_list(index)
                    raise
            check_points(new_points)
        except ValueError as exc:
            error_label.config(text=str(exc), foreground=STATUS_COLOR["critical"])
            return
        new_config = json.loads(json.dumps(config))
        new_config.update({"title": title, "notice": notice_var.get().strip(),
                           "sync_dir": sync_var.get().strip(),
                           "default_hours": hours_choices.get(hours_var.get(), 24),
                           "overview_after_min": back, "fullscreen": bool(full_var.get()),
                           "theme": theme_choices.get(theme_var.get(), "light"),
                           "points": new_points})
        try:
            save_config(config_path, new_config)
        except OSError as exc:
            error_label.config(text=f"Could not save the settings file: {exc}",
                               foreground=STATUS_COLOR["critical"])
            return
        win.destroy()
        on_saved()

    save_button.config(command=save)
    win.bind("<Escape>", lambda _e: win.destroy())
    fill_list(0)
    win.focus_set()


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
    parser.add_argument("--start-view", default="overview",
                        choices=("overview", "detail", "settings"), help=argparse.SUPPRESS)
    parser.add_argument("--theme", choices=tuple(THEMES), default=None,
                        help="light or dark display, overriding the settings file")
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args(argv)

    base = app_dir()
    if sys.stderr is None:            # packaged window program: no console to print to,
        try:                          # so keep error messages in a file beside it
            sys.stderr = open(base / "lab_monitor_errors.log", "a", buffering=1,
                              encoding="utf-8")
        except OSError:
            pass
    config_path = None if args.demo else (Path(args.config) if args.config else base / CONFIG_NAME)
    start_view = args.start_view

    while True:                       # runs again after the settings are saved
        if args.demo:
            config = json.loads(json.dumps(DEMO_CONFIG))
            data_dir = Path(tempfile.mkdtemp(prefix="lab_monitor_demo_"))
        else:
            config = load_config(config_path)
            data_dir = Path(config.get("data_dir") or "data").expanduser()
            if not data_dir.is_absolute():
                data_dir = base / data_dir

        if args.theme:
            config["theme"] = args.theme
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

        result = "closed"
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
                while True:           # light/dark switch: redraw, keep logging
                    result = run_window(config, store, pollers, syncer, events, args.demo,
                                        args.exit_after, config_path, start_view)
                    if result != "retheme":
                        break
                    config["theme"] = "dark" if theme_name(config) == "light" else "light"
                    start_view = "overview"
        except KeyboardInterrupt:
            print("\nStopped.")
        finally:
            stop.set()
        if result != "restart":
            return 1 if result == "failed" else 0
        start_view = "overview"


if __name__ == "__main__":
    sys.exit(main())
