#!/usr/bin/env python3
"""Read-only check of a Vaisala TMP1 temperature probe on its USB cable.

    python3 tmp1_check.py                 look for the cable and try to read
    python3 tmp1_check.py --port NAME     use one serial port (COM5, /dev/cu.xxx)
    python3 tmp1_check.py --scan          also try every Modbus address 1-247

On a Mac there is no driver for the Vaisala USB adapter, so no serial port
appears. In that case the script talks to the adapter's USB chip directly,
which needs two small Python packages, installed once:

    python3 -m pip install pyusb libusb-package

The probe speaks Modbus RTU (default 19200 baud, 8 data bits, no parity,
2 stop bits, address 240). This script only READS registers (function 03)
and the device identification (function 43). It never writes, so it cannot
change the probe's settings or its calibration.

Everything printed is also saved to data/tmp1_check.txt.
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import math
import os
import select
import struct
import subprocess
import sys
import time

__version__ = "0.2.0"

DEFAULT_ADDRESS = 240
BAUDS = (19200, 9600, 38400, 57600, 115200)
REG_TEMPERATURE = 0x0002      # 32-bit float, degC (register number 3)
REG_TEST_INT = 0x1F00         # always -12345
REG_TEST_FLOAT = 0x1F01       # always -123.45
SKIP_PORTS = ("bluetooth", "debug", "wlan")
MAC_SERIAL_HINTS = ("usb", "slab", "wch", "serial")   # names real USB serial ports use
VAISALA_USB = (0x1843, 0x0200)   # Vaisala USB cable / Indigo USB adapter (CP210x chip)

LINES: list[str] = []


def say(text: str = "") -> None:
    print(text)
    LINES.append(text)


# ---------------------------------------------------------------- serial port
class Port:
    """A serial port opened with pyserial if installed, else plain termios."""

    def __init__(self, name: str, baud: int, stop_bits: int = 2):
        self.name = name
        self._ser = None
        self._fd = None
        try:
            import serial  # type: ignore
        except ImportError:
            serial = None
        if serial is not None:
            self._ser = serial.Serial(name, baudrate=baud, bytesize=8, parity="N",
                                      stopbits=stop_bits, timeout=0)
            self._ser.reset_input_buffer()
            return
        if os.name != "posix":
            raise OSError("on Windows this script needs pyserial: "
                          "python -m pip install pyserial")
        import termios
        fd = os.open(name, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        attrs = termios.tcgetattr(fd)
        cflag = termios.CS8 | termios.CREAD | termios.CLOCAL
        if stop_bits == 2:
            cflag |= termios.CSTOPB
        speed = getattr(termios, f"B{baud}")
        cc = attrs[6]
        cc[termios.VMIN] = 0
        cc[termios.VTIME] = 0
        termios.tcsetattr(fd, termios.TCSANOW, [0, 0, cflag, 0, speed, speed, cc])
        termios.tcflush(fd, termios.TCIOFLUSH)
        self._fd = fd

    def write(self, data: bytes) -> None:
        if self._ser is not None:
            self._ser.write(data)
            self._ser.flush()
        else:
            os.write(self._fd, data)

    def read_frame(self, timeout: float = 1.0, gap: float = 0.08) -> bytes:
        """Collect bytes until the line has been quiet for `gap` seconds."""
        buf = b""
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            if self._ser is not None:
                chunk = self._ser.read(256)
                if not chunk:
                    time.sleep(0.01)
            else:
                ready, _, _ = select.select([self._fd], [], [], 0.02)
                chunk = os.read(self._fd, 256) if ready else b""
            if chunk:
                buf += chunk
                last = time.monotonic()
            elif buf and last is not None and time.monotonic() - last > gap:
                break
        return buf

    def close(self) -> None:
        try:
            if self._ser is not None:
                self._ser.close()
            elif self._fd is not None:
                os.close(self._fd)
        except OSError:
            pass


# ------------------------------------------------- Vaisala adapter, direct USB
class UsbTimeout(Exception):
    pass


class Cp210xUsb:
    """The adapter's Silicon Labs CP210x chip, driven directly over USB.

    Same requests a serial driver would send (Silicon Labs note AN571):
    enable the port, set speed and 8-N-2, set the DTR/RTS lines, then move
    bytes on the two bulk endpoints. Nothing is stored in the adapter.
    """
    IFC_ENABLE, SET_LINE_CTL, SET_MHS, PURGE, SET_FLOW, SET_BAUDRATE = \
        0x00, 0x03, 0x07, 0x12, 0x13, 0x1E

    def __init__(self, dev, baud: int, stop_bits: int = 2, dtr: bool = True,
                 rts: bool = True):
        self.dev = dev
        self.name = "USB adapter"
        self.notes: list[str] = []
        cfg = dev.get_active_configuration()
        intf = cfg[(0, 0)]
        self.intf = intf.bInterfaceNumber
        self.ep_in = self.ep_out = None
        for ep in intf:
            if ep.bmAttributes & 0x03 != 0x02:      # bulk endpoints only
                continue
            if ep.bEndpointAddress & 0x80:
                self.ep_in = ep.bEndpointAddress
            else:
                self.ep_out = ep.bEndpointAddress
        if self.ep_in is None or self.ep_out is None:
            raise OSError("the adapter does not have the expected data endpoints")
        self._ctrl(self.IFC_ENABLE, 1)
        self._ctrl(self.SET_BAUDRATE, 0, struct.pack("<I", baud))
        try:
            self._ctrl(self.SET_LINE_CTL, 0x0800 | (2 if stop_bits == 2 else 0))
        except Exception:
            self.notes.append("2 stop bits refused, using 1")
            self._ctrl(self.SET_LINE_CTL, 0x0800)
        try:                                        # no flow control, lines set by us
            self._ctrl(self.SET_FLOW, 0, struct.pack(
                "<IIII", 1 if dtr else 0, 0x40 if rts else 0, 128, 128))
        except Exception as exc:
            self.notes.append(f"flow setting skipped ({exc})")
        self._ctrl(self.SET_MHS, 0x0300 | (1 if dtr else 0) | (2 if rts else 0))
        self._ctrl(self.PURGE, 0x000F)

    def _ctrl(self, request: int, value: int, data: bytes | None = None) -> None:
        self.dev.ctrl_transfer(0x41, request, value, self.intf, data, 1000)

    def write(self, data: bytes) -> None:
        self.dev.write(self.ep_out, data, 1000)

    def read_frame(self, timeout: float = 1.0, gap: float = 0.08) -> bytes:
        buf = b""
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            try:
                chunk = bytes(self.dev.read(self.ep_in, 64, 30))
            except Exception as exc:
                if "timeout" not in type(exc).__name__.lower() and \
                        "timed out" not in str(exc).lower() and \
                        "timeout" not in str(exc).lower():
                    raise
                chunk = b""
            if chunk:
                buf += chunk
                last = time.monotonic()
            elif buf and last is not None and time.monotonic() - last > gap:
                break
        return buf

    def close(self) -> None:
        try:
            self._ctrl(self.IFC_ENABLE, 0)
        except Exception:
            pass
        try:
            import usb.util  # type: ignore
            usb.util.dispose_resources(self.dev)
        except Exception:
            pass


def find_vaisala_usb():
    """Return the adapter as a pyusb device, None if absent, or raise ImportError."""
    import usb.core  # type: ignore
    try:
        import libusb_package  # type: ignore
        return libusb_package.find(idVendor=VAISALA_USB[0], idProduct=VAISALA_USB[1])
    except ImportError:
        return usb.core.find(idVendor=VAISALA_USB[0], idProduct=VAISALA_USB[1])


# --------------------------------------------------------------------- Modbus
def crc16(data: bytes) -> bytes:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return struct.pack("<H", crc)


class NoReply(Exception):
    pass


def transact(port: Port, pdu: bytes, address: int, timeout: float = 1.0) -> bytes:
    """Send one request, return the reply PDU (function code onward)."""
    if pdu[0] not in (0x03, 0x2B):
        raise ValueError("only read functions are allowed")
    frame = bytes([address]) + pdu
    frame += crc16(frame)
    port.write(frame)
    reply = port.read_frame(timeout)
    if reply.startswith(frame):          # some RS-485 adapters echo what we send
        reply = reply[len(frame):]
    if not reply:
        raise NoReply("no reply")
    if len(reply) < 5 or crc16(reply[:-2]) != reply[-2:]:
        raise NoReply(f"garbled reply: {reply.hex(' ')}")
    if reply[0] != address:
        raise NoReply(f"reply from address {reply[0]}, expected {address}")
    if reply[1] & 0x80:
        raise NoReply(f"probe refused the request (exception code {reply[2]})")
    return reply[1:-2]


def read_registers(port: Port, address: int, start: int, count: int,
                   timeout: float = 1.0) -> list[int]:
    pdu = transact(port, struct.pack(">BHH", 0x03, start, count), address, timeout)
    if pdu[1] != 2 * count:
        raise NoReply("unexpected reply length")
    return list(struct.unpack(f">{count}H", pdu[2:2 + 2 * count]))


def to_float(registers: list[int]) -> float:
    """Vaisala sends the least significant 16-bit word first."""
    return struct.unpack(">f", struct.pack(">HH", registers[1], registers[0]))[0]


def read_float(port: Port, address: int, start: int, timeout: float = 1.0) -> float:
    return to_float(read_registers(port, address, start, 2, timeout))


def read_identification(port: Port, address: int) -> dict[int, str]:
    """Modbus 'Read Device Identification': vendor, model, version, serial."""
    found: dict[int, str] = {}
    for code in (1, 2, 3):                # basic, regular, extended
        try:
            pdu = transact(port, bytes([0x2B, 0x0E, code, 0x80 if code == 3 else 0x00]),
                           address)
        except NoReply:
            continue
        count = pdu[6]
        pos = 7
        for _ in range(count):
            if pos + 2 > len(pdu):
                break
            obj, length = pdu[pos], pdu[pos + 1]
            found[obj] = pdu[pos + 2:pos + 2 + length].decode("ascii", "replace").strip()
            pos += 2 + length
    return found


# ------------------------------------------------------------------ discovery
def run(cmd: list[str], limit: int = 6000) -> str:
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    return out[:limit]


def show_usb() -> None:
    say("--- USB devices the computer sees ---")
    text = ""
    if sys.platform == "darwin":
        text = run(["system_profiler", "SPUSBDataType"]) or \
               run(["system_profiler", "SPUSBHostDataType"])
        if not text.strip():
            raw = run(["ioreg", "-p", "IOUSB", "-w0", "-l"], limit=200000)
            keep = ("+-o", "idVendor", "idProduct", "USB Vendor Name",
                    "USB Product Name", "USB Serial Number")
            text = "\n".join(l for l in raw.splitlines() if any(k in l for k in keep))[:6000]
    elif sys.platform.startswith("linux"):
        text = run(["lsusb"])
    say(text.strip() or "(could not list USB devices on this system)")
    say()


def find_ports() -> list[str]:
    try:
        from serial.tools import list_ports  # type: ignore
        names = [p.device for p in list_ports.comports()]
    except ImportError:
        names = []
        for pattern in ("/dev/cu.*", "/dev/ttyUSB*", "/dev/ttyACM*"):
            names.extend(sorted(glob.glob(pattern)))
    names = [n for n in names if not any(s in n.lower() for s in SKIP_PORTS)]
    if sys.platform == "darwin":       # leave Bluetooth gadgets and the like alone
        names = [n for n in names if any(h in n.lower() for h in MAC_SERIAL_HINTS)]
    return names


# ----------------------------------------------------------------------- main
def try_port(name: str, addresses: list[int], bauds: tuple[int, ...], opener=None):
    """Return (baud, address) of the first combination that answers correctly."""
    opener = opener or (lambda baud: Port(name, baud))
    scanning = len(addresses) > 1
    if scanning:
        bauds = bauds[:2]            # a full scan takes about 1 minute per speed
        say("  scanning addresses 1-247, about 2 minutes...")
    for baud in bauds:
        try:
            port = opener(baud)
        except Exception as exc:
            say(f"  cannot open {name}: {exc}")
            return None
        try:
            for address in addresses:
                try:
                    value = read_float(port, address, REG_TEST_FLOAT,
                                       0.25 if scanning else 1.0)
                except NoReply as exc:
                    if len(addresses) == 1:
                        say(f"  {baud} baud, address {address}: {exc}")
                    continue
                say(f"  {baud} baud, address {address}: test value {value:.2f} "
                    f"(should be -123.45)")
                if abs(value + 123.45) < 0.01:
                    return baud, address
        finally:
            port.close()
    return None


LABELS = {0: "vendor", 1: "product code", 2: "version", 3: "vendor URL",
          4: "product name", 5: "model", 0x80: "serial number",
          0x81: "calibration date", 0x82: "calibration text"}


def read_probe(opener, name: str, hit: tuple[int, int], count: int) -> bool:
    """Identification, raw registers and a few temperature readings."""
    baud, address = hit
    port = opener(baud)
    try:
        test = read_registers(port, address, REG_TEST_INT, 1)[0]
        say(f"  integer test register: {test - 65536 if test > 32767 else test} "
            f"(should be -12345)")
        for obj, text in sorted(read_identification(port, address).items()):
            say(f"  identification {LABELS.get(obj, hex(obj))}: {text}")
        raw = read_registers(port, address, 0x0000, 4)
        say("  registers 0-3 (raw): " + " ".join(f"{r:04X}" for r in raw))
        say()
        temps = []
        for i in range(max(1, count)):
            value = read_float(port, address, REG_TEMPERATURE)
            temps.append(value)
            say(f"  reading {i + 1}: {value:.3f} degC")
            time.sleep(1.0)
        good = [t for t in temps if not math.isnan(t)]
        if good:
            say()
            say(f"RESULT: READING OK  temperature = {sum(good) / len(good):.2f} degC  "
                f"({name}, {baud} baud, address {address})")
            return True
    except NoReply as exc:
        say(f"  stopped: {exc}")
    finally:
        port.close()
    return False


def try_usb(addresses: list[int], count: int, dev=None) -> bool:
    say("--- Trying the Vaisala adapter directly over USB ---")
    if dev is None:
        try:
            dev = find_vaisala_usb()
        except ImportError:
            say("  This needs two Python packages. Install them once with:")
            say("      python3 -m pip install pyusb libusb-package")
            say("  then run this script again.")
            return False
        except Exception as exc:
            say(f"  could not search USB: {exc}")
            return False
    if dev is None:
        say("  adapter not found on USB (is it plugged in?)")
        return False
    try:
        cfg = dev.get_active_configuration()
        eps = ", ".join(f"{ep.bEndpointAddress:#04x}" for ep in cfg[(0, 0)])
        say(f"  adapter found, version {getattr(dev, 'bcdDevice', 0):#06x}, endpoints {eps}")
    except Exception as exc:
        say(f"  adapter found but could not be opened: {exc}")
        return False
    # The adapter may use the DTR/RTS lines to switch its RS-485 driver, so try
    # the usual combinations: both on (what a terminal program does) first.
    for dtr, rts in ((True, True), (True, False), (False, True), (False, False)):
        label = f"USB adapter, DTR {'on' if dtr else 'off'}, RTS {'on' if rts else 'off'}"
        say(f"  {label}")
        opener = lambda baud, d=dtr, r=rts: Cp210xUsb(dev, baud, dtr=d, rts=r)
        bauds = BAUDS if (dtr and rts) else BAUDS[:1]
        hit = try_port(label, addresses, bauds, opener)
        if hit and read_probe(opener, label, hit, count):
            return True
    return False


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--port", help="serial port to use (default: try each one found)")
    ap.add_argument("--address", type=int, default=DEFAULT_ADDRESS)
    ap.add_argument("--scan", action="store_true", help="try every address 1-247")
    ap.add_argument("--count", type=int, default=5, help="readings to take")
    args = ap.parse_args()

    say(f"TMP1 check v{__version__}  {dt.datetime.now():%Y-%m-%d %H:%M:%S}  "
        f"{sys.platform}  python {sys.version.split()[0]}")
    say()
    show_usb()

    ports = [args.port] if args.port else find_ports()
    say("--- Serial ports ---")
    say("\n".join(ports) if ports else "(none found)")
    say()
    ok = False
    if not ports:
        say("No serial port for the adapter (expected on a Mac: Vaisala's driver is")
        say("Windows only). Trying the adapter directly over USB instead.")
        say()
    addresses = list(range(1, 248)) if args.scan else [args.address]
    for name in ports:
        say(f"--- Trying {name} ---")
        hit = try_port(name, addresses, BAUDS)
        if hit and read_probe(lambda b, n=name: Port(n, b), name, hit, args.count):
            ok = True
            break

    if not ok and not args.port:
        ok = try_usb(addresses, args.count)
    if not ok:
        say()
        say("RESULT: NO READING from the probe.")

    out_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, "tmp1_check.txt")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(LINES) + "\n")
    print(f"\nSaved to {path}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
