"""Simulated Synergy Quattro chamber controller for the tests (answers on 127.0.0.1 only)."""
import socket, sys, threading
port = int(sys.argv[1])
REPLY = {"*IDN?": "Tidal Engineering,Synergy Quattro,123,3.0.8", "? C1": "23.1 C", "? C2": "49.8", "? SP1": "23.0", "? SP2": "50.0"}
def handle(c):
    buf = b""
    try:
        while True:
            d = c.recv(64)
            if not d: break
            buf += d
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                cmd = line.decode().strip()
                c.sendall((REPLY.get(cmd, "ERR") + "\r\n").encode())
    except OSError:
        pass
    finally:
        c.close()
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", port)); s.listen(5)
while True:
    c, _ = s.accept(); threading.Thread(target=handle, args=(c,), daemon=True).start()
