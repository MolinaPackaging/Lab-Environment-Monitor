#!/usr/bin/env python3
"""
Omega iTHX-SD reader
====================
Quick reading tool for the Omega iTHX-SD temperature / humidity monitor.
Talks to the unit over a direct Ethernet cable using the plain-text commands
on TCP port 2000 that the iTHX-SD manual documents (section 4.9.1).

Two ways to use it:

  python3 ithx_reader.py                 one reading plus a connection check
  python3 ithx_reader.py --log           keep logging to a daily CSV file

Useful options:

  --host 192.168.1.200    the unit's IP address (this is the factory default)
  --interval 30           seconds between readings when logging
  --location "Corrugated Lab room"
  --out  <folder>         where files go (default: a "data" folder beside
                          this script)

Every run also writes "ithx_check.txt" in the output folder with the raw
replies from the unit, so problems can be diagnosed afterwards.

Requirements: Python 3.8+ and nothing else (standard library only), so it
can later be packaged as a single .exe the same way as the Crush Reader.
"""

from __future__ import annotations

import argparse
import csv
import re
import socket
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

__version__ = "0.1.0"

DEFAULT_HOST = "192.168.1.200"   # factory default, per the manual
DEFAULT_PORT = 2000              # "Local Port" for commands
WEB_PORT = 80                    # the unit's own web page
TIMEOUT_SECONDS = 4.0
DEVICE_NAME = "Omega iTHX-SD"

CSV_HEADER = ["timestamp_utc", "timestamp_local", "location", "device",
              "sensor", "quantity", "value", "unit"]

QUANTITY = {"T": ("temperature", "degC"),
            "H": ("relative_humidity", "%RH"),
            "D": ("dew_point", "degC")}

# *SRAC reply looks like: T1+023.4H1+045.6D1+011.2T2+000.0H2+000.0D2+000.0;
SRAC_PATTERN = re.compile(r"([THD])([12])\s*([+-]?\d+(?:\.\d+)?)")
NUMBER_PATTERN = re.compile(r"[+-]?\d+(?:\.\d+)?")


# ---------------------------------------------------------------------------
#  Talking to the unit
# ---------------------------------------------------------------------------

def send_command(host: str, port: int, command: str,
                 timeout: float = TIMEOUT_SECONDS) -> str:
    """Open a connection, send one command, return the raw text reply."""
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
            joined = b"".join(chunks)
            if joined.endswith((b"\r", b"\n", b";")):
                break
            # After the first bytes arrive, only wait briefly for the rest.
            sock.settimeout(0.5)
        return b"".join(chunks).decode("ascii", errors="replace")


def port_is_open(host: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def parse_all_readings(reply: str) -> list[tuple[str, str, float]]:
    """Parse a *SRAC reply into (sensor, letter, value) tuples."""
    readings = []
    for letter, probe, number in SRAC_PATTERN.findall(reply):
        readings.append((f"probe{probe}", letter, float(number)))
    return readings


def parse_single(reply: str) -> Optional[float]:
    match = NUMBER_PATTERN.search(reply)
    return float(match.group()) if match else None


def read_unit(host: str, port: int) -> tuple[list[tuple[str, str, float]], dict]:
    """Read temperature, humidity and dew point.

    Tries the all-in-one command first, then falls back to one command per
    quantity. Returns the readings and a dict of raw replies for the log.
    """
    raw: dict[str, str] = {}
    readings: list[tuple[str, str, float]] = []

    try:
        raw["*SRAC"] = send_command(host, port, "*SRAC")
        readings = parse_all_readings(raw["*SRAC"])
    except OSError as exc:
        raw["*SRAC"] = f"ERROR: {exc}"

    if not readings:
        for letter, command in (("T", "*SRTC"), ("H", "*SRH"), ("D", "*SRDC")):
            try:
                raw[command] = send_command(host, port, command)
                value = parse_single(raw[command])
                if value is not None:
                    readings.append(("probe1", letter, value))
            except OSError as exc:
                raw[command] = f"ERROR: {exc}"
    return readings, raw


# ---------------------------------------------------------------------------
#  Files
# ---------------------------------------------------------------------------

def safe_name(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "-", text).strip("-") or "pc"


def daily_csv_path(out_dir: Path, now_utc: datetime) -> Path:
    pc = safe_name(socket.gethostname().split(".")[0])
    return out_dir / f"{pc}_{now_utc:%Y-%m-%d}.csv"


def append_rows(out_dir: Path, location: str,
                readings: list[tuple[str, str, float]]) -> Path:
    now_utc = datetime.now(timezone.utc)
    now_local = now_utc.astimezone()
    path = daily_csv_path(out_dir, now_utc)
    is_new = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        if is_new:
            writer.writerow(CSV_HEADER)
        for sensor, letter, value in readings:
            quantity, unit = QUANTITY[letter]
            writer.writerow([now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                             now_local.strftime("%Y-%m-%d %H:%M:%S"),
                             location, DEVICE_NAME, sensor, quantity,
                             f"{value:.1f}", unit])
    return path


def write_check(out_dir: Path, lines: list[str]) -> None:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with (out_dir / "ithx_check.txt").open("a", encoding="utf-8") as handle:
        handle.write(f"--- {stamp}  ithx_reader {__version__} ---\n")
        for line in lines:
            handle.write(line + "\n")
        handle.write("\n")


def describe(readings: list[tuple[str, str, float]]) -> str:
    parts = []
    for sensor, letter, value in readings:
        quantity, unit = QUANTITY[letter]
        parts.append(f"{sensor} {quantity} {value:.1f} {unit}")
    return "; ".join(parts)


# ---------------------------------------------------------------------------
#  Modes
# ---------------------------------------------------------------------------

def run_check(args, out_dir: Path) -> int:
    lines = [f"host {args.host}  command port {args.port}",
             f"this computer: {socket.gethostname()}"]
    web = port_is_open(args.host, WEB_PORT)
    cmd = port_is_open(args.host, args.port)
    lines.append(f"web page port {WEB_PORT} reachable: {web}")
    lines.append(f"command port {args.port} reachable: {cmd}")

    readings: list[tuple[str, str, float]] = []
    if cmd:
        readings, raw = read_unit(args.host, args.port)
        for command, reply in raw.items():
            lines.append(f"{command} -> {reply!r}")
        try:
            lines.append(f"*SRYS -> {send_command(args.host, args.port, '*SRYS')!r}")
        except OSError as exc:
            lines.append(f"*SRYS -> ERROR: {exc}")

    if readings:
        path = append_rows(out_dir, args.location, readings)
        lines.append(f"READING OK: {describe(readings)}")
        lines.append(f"saved to {path.name}")
    elif cmd:
        lines.append("Connected, but could not understand the reply.")
    else:
        lines.append("NO CONNECTION. Check: the cable, that this computer's "
                     "Ethernet adapter has a manual address such as "
                     "192.168.1.100 (mask 255.255.255.0), and the unit's own "
                     "address (press its TIME/IP button to show it).")

    for line in lines:
        print(line)
    write_check(out_dir, lines)
    return 0 if readings else 1


def run_log(args, out_dir: Path) -> int:
    print(f"Logging {args.host} every {args.interval:g} s into {out_dir}")
    print("Press Ctrl+C to stop.")
    failures = 0
    taken = 0
    try:
        while args.count is None or taken < args.count:
            started = time.monotonic()
            readings, raw = read_unit(args.host, args.port)
            stamp = datetime.now().strftime("%H:%M:%S")
            if readings:
                append_rows(out_dir, args.location, readings)
                print(f"{stamp}  {describe(readings)}")
                failures = 0
            else:
                failures += 1
                print(f"{stamp}  no reading ({failures} in a row)")
                if failures in (1, 10):
                    write_check(out_dir, [f"no reading: {raw}"])
            taken += 1
            if args.count is not None and taken >= args.count:
                break
            time.sleep(max(0.0, args.interval - (time.monotonic() - started)))
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read an Omega iTHX-SD over Ethernet (TCP port 2000).")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--location", default="Corrugated Lab room")
    parser.add_argument("--out", default=None,
                        help='output folder (default: "data" beside this script)')
    parser.add_argument("--log", action="store_true",
                        help="keep logging until stopped")
    parser.add_argument("--interval", type=float, default=30.0,
                        help="seconds between readings when logging")
    parser.add_argument("--count", type=int, default=None,
                        help="stop after this many readings (logging mode)")
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args(argv)

    if getattr(sys, "frozen", False):          # running as a packaged .exe
        base = Path(sys.executable).resolve().parent
    else:
        base = Path(__file__).resolve().parent
    out_dir = Path(args.out).expanduser() if args.out else base / "data"
    out_dir.mkdir(parents=True, exist_ok=True)

    return run_log(args, out_dir) if args.log else run_check(args, out_dir)


if __name__ == "__main__":
    sys.exit(main())
