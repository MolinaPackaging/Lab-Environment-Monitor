#!/usr/bin/env python3
"""
Watlow F4T check (Tenney reach-in chamber)
==========================================
Read-only connection test for the reach-in chamber's Watlow F4T controller
over Ethernet.

It only ever sends QUERY commands (the ones that end in "?"), which ask the
controller for a value. It refuses to send anything else, so it cannot change
a setpoint, a unit setting or a running profile.

    python3 f4t_check.py --host 192.168.0.222

What it does:
  1. checks which services answer: the text command port (SCPI, 5025) and
     Modbus TCP (502)
  2. asks for the controller identity, the temperature units it reports in,
     and the process value and setpoint of control loops 1 and 2 (plus the
     cascade loop, in case this chamber uses one)
  3. saves everything, including the raw replies, to data/f4t_check.txt

Commands and port are from the F4T Setup and Operations manual
(chapter on communications, "SCPI Command List").
"""

from __future__ import annotations

import argparse
import re
import socket
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

__version__ = "0.1.0"

DEFAULT_HOST = "192.168.0.222"     # factory default when the F4T is set to a fixed address
SCPI_PORT = 5025
MODBUS_PORT = 502

QUERIES = [
    ("controller identity", "*IDN?"),
    ("temperature units", ":UNIT:TEMPERATURE?"),
    ("loop 1 value", ":SOURCE:CLOOP1:PVALUE?"),
    ("loop 1 setpoint", ":SOURCE:CLOOP1:SPOINT?"),
    ("loop 2 value", ":SOURCE:CLOOP2:PVALUE?"),
    ("loop 2 setpoint", ":SOURCE:CLOOP2:SPOINT?"),
    ("cascade 1 outer value", ":SOURCE:CASCADE1:OUTER:PVALUE?"),
    ("cascade 1 inner value", ":SOURCE:CASCADE1:INNER:PVALUE?"),
    ("cascade 1 setpoint", ":SOURCE:CASCADE1:SPOINT?"),
    ("profile state", ":PROGRAM:SELECTED:STATE?"),
]

NUMBER = re.compile(r"[+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?")


def port_is_open(host: str, port: int, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def read_reply(sock: socket.socket, timeout: float) -> str:
    sock.settimeout(timeout)
    chunks = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            data = sock.recv(512)
        except socket.timeout:
            break
        if not data:
            break
        chunks.append(data)
        if b"".join(chunks).endswith((b"\r", b"\n")):
            break
        sock.settimeout(0.6)
    return b"".join(chunks).decode("ascii", errors="replace")


def ask_all(host: str, port: int, ending: str) -> list[tuple[str, str, str]]:
    results = []
    with socket.create_connection((host, port), timeout=4.0) as sock:
        for label, command in QUERIES:
            if not command.endswith("?"):
                raise ValueError("refusing to send a command that is not a query")
            sock.sendall((command + ending).encode("ascii"))
            results.append((label, command, read_reply(sock, 2.5)))
    return results


def first_number(text: str) -> Optional[float]:
    match = NUMBER.search(text)
    return float(match.group()) if match else None


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only check of a Watlow F4T controller")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=SCPI_PORT)
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)

    base = Path(__file__).resolve().parent
    out_dir = Path(args.out).expanduser() if args.out else base / "data"
    out_dir.mkdir(parents=True, exist_ok=True)

    lines = [f"host {args.host}", f"this computer: {socket.gethostname()}"]
    scpi_open = port_is_open(args.host, args.port)
    modbus_open = port_is_open(args.host, MODBUS_PORT)
    lines.append(f"text command port (SCPI, {args.port}) reachable: {scpi_open}")
    lines.append(f"Modbus TCP port ({MODBUS_PORT}) reachable: {modbus_open}")

    ok = False
    if scpi_open:
        answered = []
        for ending_name, ending in (("LF", "\n"), ("CR+LF", "\r\n")):
            try:
                answered = ask_all(args.host, args.port, ending)
            except OSError as exc:
                lines.append(f"command port error with {ending_name}: {exc}")
                continue
            lines.append(f"line ending tried: {ending_name}")
            for label, command, reply in answered:
                lines.append(f"  {label:22s} {command:32s} -> {reply!r}")
            if any(reply.strip() for _l, _c, reply in answered):
                break
        values = {label: first_number(reply) for label, _c, reply in answered
                  if label not in ("controller identity", "temperature units", "profile state")}
        if values.get("loop 1 value") is not None:
            ok = True
            parts = [f"{label} {value:g}" for label, value in values.items() if value is not None]
            lines.append("READING OK: " + "; ".join(parts))
        else:
            lines.append("Connected to the command port, but got no usable reply.")
    elif modbus_open:
        lines.append("The controller is reachable on Modbus only; the text command port is closed.")
    else:
        lines.append("NO CONNECTION. On the F4T: Menu, Settings, Network, Ethernet shows its "
                     "IP address and whether it is Fixed or DHCP. This computer's Ethernet "
                     "adapter needs an address in the same range (same first three numbers).")

    for line in lines:
        print(line)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with (out_dir / "f4t_check.txt").open("a", encoding="utf-8") as handle:
        handle.write(f"--- {stamp}  f4t_check {__version__} ---\n")
        handle.write("\n".join(lines) + "\n\n")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
