"""Simulated Omega iTHX-SD for the tests (answers on 127.0.0.1 only)."""
import socket, sys, threading
mode = sys.argv[1]; port = int(sys.argv[2])
REPLY = {"*SRAC": "T1+023.4H1+045.6D1+011.2T2+000.0H2+000.0D2+000.0;\r",
         "*SRTC": "023.4\r", "*SRH": "045.6\r", "*SRDC": "011.2\r", "*SRYS": "AC\r"}
def handle(c):
    try:
        cmd = c.recv(64).decode().strip()
        if mode == "single" and cmd == "*SRAC":
            return
        if cmd in REPLY: c.sendall(REPLY[cmd].encode())
    except OSError:
        pass
    finally:
        c.close()
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", port)); s.listen(5)
while True:
    c, _ = s.accept(); threading.Thread(target=handle, args=(c,), daemon=True).start()
