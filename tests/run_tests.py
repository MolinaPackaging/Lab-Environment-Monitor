#!/usr/bin/env python3
"""Checks run before every release, against simulated devices (no hardware).

    python tests/run_tests.py                     test the source
    python tests/run_tests.py --exe LabMonitor.exe   test the packaged program

1. Logging: run the program without a window against a simulated iTHX-SD,
   Synergy Quattro and Watlow F4T, and check the CSV it writes.
2. Window: open the live display with simulated data and let it close itself.
3. Vaisala probe (source only): read through a pretend USB adapter.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import socket
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
PORTS = {"ithx": 12000, "quattro": 15000, "f4t": 15025}
EXPECTED = {   # point name -> quantity -> value the simulators return
    "Sim iTHX": {"temperature": 23.4, "relative_humidity": 45.6},
    "Sim walk-in": {"temperature": 23.1, "relative_humidity": 49.8,
                    "temperature_setpoint": 23.0, "relative_humidity_setpoint": 50.0},
    "Sim reach-in": {"temperature": 23.0, "relative_humidity": 52.8,
                     "temperature_setpoint": 23.0, "relative_humidity_setpoint": 50.0},
}


def wait_for_port(port: int, seconds: float = 10.0) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
            return
        except OSError:
            time.sleep(0.2)
    raise SystemExit(f"FAIL: simulator on port {port} did not start")


def test_logging(program: list[str]) -> None:
    sims = [
        subprocess.Popen([sys.executable, str(HERE / "mock_ithx.py"), "all", str(PORTS["ithx"])]),
        subprocess.Popen([sys.executable, str(HERE / "mock_quattro.py"), str(PORTS["quattro"])]),
        subprocess.Popen([sys.executable, str(HERE / "mock_f4t.py"), str(PORTS["f4t"])]),
    ]
    try:
        for port in PORTS.values():
            wait_for_port(port)
        with tempfile.TemporaryDirectory() as tmp:
            config = {"data_dir": str(Path(tmp) / "data"), "points": [
                {"name": "Sim iTHX", "driver": "ithx", "host": "127.0.0.1",
                 "port": PORTS["ithx"], "interval_s": 2},
                {"name": "Sim walk-in", "driver": "quattro", "host": "127.0.0.1",
                 "port": PORTS["quattro"], "interval_s": 2},
                {"name": "Sim reach-in", "driver": "f4t", "host": "127.0.0.1",
                 "port": PORTS["f4t"], "interval_s": 2},
            ]}
            config_path = Path(tmp) / "config.json"
            config_path.write_text(json.dumps(config), encoding="utf-8")
            done = subprocess.run(program + ["--headless", "--config", str(config_path),
                                             "--exit-after", "8"], timeout=120)
            if done.returncode != 0:
                raise SystemExit(f"FAIL: logging run exited with code {done.returncode}")
            files = list((Path(tmp) / "data").glob("*.csv"))
            if len(files) != 1:
                raise SystemExit(f"FAIL: expected one CSV file, found {len(files)}")
            seen: dict[str, dict[str, float]] = {}
            with files[0].open(newline="", encoding="utf-8") as handle:
                for row in csv.DictReader(handle):
                    seen.setdefault(row["location"], {})[row["quantity"]] = float(row["value"])
            for name, quantities in EXPECTED.items():
                for quantity, value in quantities.items():
                    got = seen.get(name, {}).get(quantity)
                    if got is None or abs(got - value) > 0.051:
                        raise SystemExit(f"FAIL: {name} {quantity}: expected {value}, got {got}")
        print("PASS  logging: 3 simulated devices written to CSV with the right values")
    finally:
        for sim in sims:
            sim.kill()


def test_window(program: list[str]) -> None:
    done = subprocess.run(program + ["--demo", "--exit-after", "8"], timeout=180)
    if done.returncode != 0:
        raise SystemExit(f"FAIL: window run exited with code {done.returncode}")
    print("PASS  window: live display opened, drew and closed without errors")


def test_vaisala() -> None:
    sys.path.insert(0, str(ROOT))
    import lab_monitor as m

    class Timeout(Exception):
        pass

    class Endpoint:
        def __init__(self, address: int):
            self.bEndpointAddress, self.bmAttributes = address, 2

    class Interface(list):
        bInterfaceNumber = 0

    class Adapter:
        """Answers only when set up the way the real adapter needs."""
        def __init__(self):
            self.state = {}
            self.rx = b""
            self.functions = set()

        def get_active_configuration(self):
            return {(0, 0): Interface([Endpoint(0x02), Endpoint(0x82)])}

        def ctrl_transfer(self, rtype, request, value, index, data=None, timeout=None):
            self.state[request] = bytes(data) if data else value

        def write(self, endpoint, data, timeout=None):
            frame = bytes(data)
            self.functions.add(frame[1])
            ready = (self.state.get(0x00) == 1 and self.state.get(0x03) == 0x0802
                     and self.state.get(0x07) == 0x0301
                     and self.state.get(0x1E) == struct.pack("<I", 19200))
            if not ready or frame[0] != 240 or m._crc16(frame[:-2]) != frame[-2:]:
                return
            high, low = struct.unpack(">HH", struct.pack(">f", 23.87))
            body = bytes([240, 3, 4]) + struct.pack(">HH", low, high)
            self.rx = body + m._crc16(body)

        def read(self, endpoint, size, timeout=None):
            if not self.rx:
                raise Timeout("timed out")
            out, self.rx = self.rx[:5], self.rx[5:]
            return out

    adapter = Adapter()
    m._find_vaisala_usb = lambda: adapter
    readings = m.read_vaisala({"name": "ref", "driver": "vaisala"})
    value = readings[0][2]
    if readings[0][1] != "temperature" or math.isnan(value) or abs(value - 23.87) > 0.001:
        raise SystemExit(f"FAIL: Vaisala reading {readings}")
    if adapter.functions != {3}:
        raise SystemExit(f"FAIL: sent Modbus functions {adapter.functions}, only 3 (read) allowed")
    print("PASS  Vaisala probe: read through a pretend USB adapter, read requests only")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--exe", help="test this packaged program instead of the source")
    ap.add_argument("--no-window", action="store_true", help="skip the window test")
    args = ap.parse_args()
    program = [str(Path(args.exe).resolve())] if args.exe else \
        [sys.executable, str(ROOT / "lab_monitor.py")]
    test_logging(program)
    if not args.exe:
        test_vaisala()
    if args.no_window:
        print("SKIP  window test")
    elif os.name != "nt" and sys.platform != "darwin" and not os.environ.get("DISPLAY"):
        print("SKIP  window test (no display)")
    else:
        test_window(program)
    print("ALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
