#!/usr/bin/env python3
"""
Synergy Quattro check (Tenney walk-in chamber)
==============================================
Read-only connection test for the walk-in chamber's Synergy Quattro
controller over a direct Ethernet cable.

It only ever sends QUERY commands (the ones that start with "?"), which ask
the controller for a value. It never sends a set command ("="), so it cannot
change a setpoint or any chamber setting.

    python3 quattro_check.py                    uses 10.10.1.3
    python3 quattro_check.py --host 10.10.1.3

What it does:
  1. checks which of the controller's services answer (web page, FTP,
     command port 5000)
  2. asks for the chamber temperature, humidity and both setpoints
  3. saves everything, including the raw replies, to data/quattro_check.txt

Per the Synergy manual, the command port is 5000 and only answers when
"TCP/IP Server" is set to Enabled under the COMM button on the controller.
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

DEFAULT_HOST = "10.10.1.3"     # the address shown in the chamber's log export
COMMAND_PORT = 5000
SERVICES = [("web page", 80), ("FTP (log files)", 21), ("command port", COMMAND_PORT)]

# Read-only queries, from Appendix A of the Synergy manual.
QUERIES = [
    ("controller identity", "*IDN?"),
    ("temperature (channel 1)", "? C1"),
    ("humidity (channel 2)", "? C2"),
    ("temperature setpoint", "? SP1"),
    ("humidity setpoint", "? SP2"),
]

NUMBER = re.compile(r"[+-]?\d+(?:\.\d+)?")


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
    """Send every query over one connection. Returns (label, command, reply)."""
    results = []
    with socket.create_connection((host, port), timeout=4.0) as sock:
        banner = read_reply(sock, 0.8)             # some servers greet first
        if banner.strip():
            results.append(("greeting", "", banner))
        for label, command in QUERIES:
            if not command.startswith(("?", "*IDN?")):
                raise ValueError("refusing to send a non-query command")
            sock.sendall((command + ending).encode("ascii"))
            results.append((label, command, read_reply(sock, 3.0)))
    return results


def first_number(text: str) -> Optional[float]:
    match = NUMBER.search(text)
    return float(match.group()) if match else None


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only check of a Synergy Quattro controller")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=COMMAND_PORT)
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)

    base = Path(__file__).resolve().parent
    out_dir = Path(args.out).expanduser() if args.out else base / "data"
    out_dir.mkdir(parents=True, exist_ok=True)

    lines = [f"host {args.host}", f"this computer: {socket.gethostname()}"]
    open_ports = {}
    for name, port in SERVICES:
        port = args.port if name == "command port" else port
        open_ports[name] = port_is_open(args.host, port)
        lines.append(f"{name} (port {port}) reachable: {open_ports[name]}")

    ok = False
    if open_ports["command port"]:
        answered = []
        for ending_name, ending in (("CR+LF", "\r\n"), ("CR", "\r")):
            try:
                answered = ask_all(args.host, args.port, ending)
            except OSError as exc:
                lines.append(f"command port error with {ending_name}: {exc}")
                continue
            lines.append(f"line ending tried: {ending_name}")
            for label, command, reply in answered:
                lines.append(f"  {label:26s} {command:6s} -> {reply!r}")
            if any(reply.strip() for label, _c, reply in answered if label != "greeting"):
                break
        values = {label: first_number(reply) for label, _c, reply in answered
                  if label not in ("greeting", "controller identity")}
        if values.get("temperature (channel 1)") is not None:
            ok = True
            parts = [f"{label} {value:g}" for label, value in values.items() if value is not None]
            lines.append("READING OK: " + "; ".join(parts))
        else:
            lines.append("Connected to the command port, but got no usable reply.")
    elif any(open_ports.values()):
        lines.append("The controller is reachable, but the command port is closed. "
                     "On the controller: COMM button, TCP/IP Server folder, set to Enabled.")
    else:
        lines.append("NO CONNECTION. Check on the controller (COMM button, Ethernet "
                     "folder) what its IP address is, and give this computer's "
                     "Ethernet adapter an address in the same range, for example "
                     "10.10.1.100 with mask 255.255.255.0 for a chamber at 10.10.1.3.")

    for line in lines:
        print(line)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with (out_dir / "quattro_check.txt").open("a", encoding="utf-8") as handle:
        handle.write(f"--- {stamp}  quattro_check {__version__} ---\n")
        handle.write("\n".join(lines) + "\n\n")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
