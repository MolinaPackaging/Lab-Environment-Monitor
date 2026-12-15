"""Simulated Watlow F4T chamber controller for the tests (answers on 127.0.0.1 only)."""
import socket, sys, threading
port = int(sys.argv[1])
REPLY = {"*IDN?": "Watlow,F4T,0039928,04:07:0012", ":UNIT:TEMPERATURE?": "C", ":SOURCE:CLOOP1:PVALUE?": "23.001848", ":SOURCE:CLOOP1:SPOINT?": "23.0", ":SOURCE:CLOOP2:PVALUE?": "52.841930", ":SOURCE:CLOOP2:SPOINT?": "50.0", ":PROGRAM:SELECTED:STATE?": "RUNNING"}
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
                if cmd in REPLY: c.sendall((REPLY[cmd] + "\n").encode())
    except OSError:
        pass
    finally:
        c.close()
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", port)); s.listen(5)
while True:
    c, _ = s.accept(); threading.Thread(target=handle, args=(c,), daemon=True).start()
