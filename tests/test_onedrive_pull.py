#!/usr/bin/env python3
"""Tests onedrive_pull.py against a pretend OneDrive on 127.0.0.1."""
import base64
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "tools"
SHARE = "https://1drv.ms/f/c/abc123/IgBHexample?e=5:xyz&at=9"
REDEEM = base64.urlsafe_b64encode(SHARE.encode()).decode().rstrip("=")
BROWSER_LINK = f"https://onedrive.live.com/?id=%2Fpersonal%2Fabc123%2FDocuments%2FEnv&redeem={REDEEM}&ga=1"
STATE = {"shared_seen": False, "token_ok": True, "requests": []}
FILES = {   # id -> (folder id, name, content, modified, has download url in the listing)
    "F1": ("ROOT", "LAB1-PC_2026-12-15.csv", b"a,b\n1,2\n" * 50, "2026-12-15T23:59:40Z", True),
    "F2": ("ROOT", "LAB1-PC_2026-12-16.csv", b"a,b\n3,4\n" * 70, "2026-12-16T23:59:41.1234567Z", True),
    "F3": ("ROOT", "LAB1-PC_2026-12-17.csv", b"a,b\n5,6\n" * 20, "2026-12-17T15:00:00Z", False),
    "F4": ("SUB", "CORR-PC_2026-12-17.csv", b"x\n" * 10, "2026-12-17T14:00:00Z", True),
    "F5": ("ROOT", "~$lock.tmp", b"zz", "2026-12-17T14:00:00Z", True),
}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, status, payload, raw=False):
        body = payload if raw else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def item(self, fid, listing=True):
        parent, name, content, modified, has_url = FILES[fid]
        out = {"id": fid, "name": name, "size": len(content), "file": {},
               "lastModifiedDateTime": modified}
        if has_url or not listing:
            out["@content.downloadUrl"] = f"http://127.0.0.1:{self.server.server_port}/dl/{fid}?tempauth=t"
        return out

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if self.path == "/token" and body.get("appId") and STATE["token_ok"]:
            return self.send(200, {"authScheme": "badger", "token": "eyJtest", "expiryTimeUtc": "x"})
        self.send(400, {"error": {"code": "badRequest", "message": "no"}})

    def do_GET(self):
        STATE["requests"].append(self.path)
        path = self.path.split("?")[0]
        if path.startswith("/dl/"):
            return self.send(200, FILES[path[4:]][2], raw=True)
        if self.headers.get("Authorization") != "Badger eyJtest" or self.headers.get("Prefer") != "autoredeem":
            return self.send(401, {"error": {"code": "unauthenticated", "message": "need token"}})
        base = f"http://127.0.0.1:{self.server.server_port}/v2"
        if path == f"/v2/shares/u!{REDEEM}/driveitem":
            STATE["shared_seen"] = True
            return self.send(200, {"id": "ROOT", "name": "EnvironmentalMonitoring", "folder": {},
                                   "parentReference": {"driveId": "D1"}})
        if path.startswith("/v2/shares/"):
            return self.send(404, {"error": {"code": "itemNotFound", "message": "bad share"}})
        if not STATE["shared_seen"]:
            return self.send(403, {"error": {"code": "accessDenied", "message": "share first"}})
        if path == "/v2/drives/D1/items/ROOT/children":
            root = [self.item(f) for f, v in FILES.items() if v[0] == "ROOT"]
            root.append({"id": "SUB", "name": "Corrugated Lab", "folder": {}})
            if "page=2" in self.path:
                return self.send(200, {"value": root[2:]})
            return self.send(200, {"value": root[:2],
                                   "@odata.nextLink": f"{base}/drives/D1/items/ROOT/children?page=2"})
        if path == "/v2/drives/D1/items/SUB/children":
            return self.send(200, {"value": [self.item(f) for f, v in FILES.items() if v[0] == "SUB"]})
        if path.startswith("/v2/drives/D1/items/") and path.split("/")[-1] in FILES:
            return self.send(200, self.item(path.split("/")[-1], listing=False))
        self.send(404, {"error": {"code": "itemNotFound", "message": path}})


def main():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    root = f"http://127.0.0.1:{server.server_port}"
    env = dict(os.environ, LABPULL_TOKEN_URL=f"{root}/token",
               LABPULL_API_BASES=f"{root}/wrong,{root}/v2")

    def pull(*args):
        done = subprocess.run([sys.executable, str(HERE / "onedrive_pull.py"), *args],
                              env=env, capture_output=True, text=True, timeout=60)
        return done.returncode, done.stdout + done.stderr

    def check(condition, what):
        print(("PASS  " if condition else "FAIL  ") + what)
        if not condition:
            raise SystemExit(1)

    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "Lab Temperature and RH"
        dest.mkdir()
        (dest / "kept_by_user.txt").write_text("mine")
        config = Path(tmp) / "cfg.json"
        config.write_text(json.dumps({"share_link": BROWSER_LINK, "destination": str(dest)}))

        code, out = pull("--config", str(config), "--check")
        check(code == 0 and "CHECK OK" in out and "files in the shared folder: 4" in out,
              "check lists 4 files through the browser-style link (paging, subfolder, temp file skipped)")
        check(sorted(p.name for p in dest.iterdir()) == ["kept_by_user.txt"], "check copies nothing")
        check("eyJtest" not in out and "tempauth" not in out and "1drv.ms" not in out,
              "output shows no token, download address or sharing link")

        code, out = pull("--config", str(config))
        got = sorted(str(p.relative_to(dest)) for p in dest.rglob("*") if p.is_file())
        check(code == 0 and "4 copied" in out, "first run copies 4 files")
        check(got == ["Corrugated Lab/CORR-PC_2026-12-17.csv", "LAB1-PC_2026-12-15.csv",
                      "LAB1-PC_2026-12-16.csv", "LAB1-PC_2026-12-17.csv", "_last_sync.txt",
                      "kept_by_user.txt"], "files land with their folders; nothing else touched")
        check((dest / "LAB1-PC_2026-12-17.csv").read_bytes() == FILES["F3"][2],
              "file without a listed download address is fetched correctly")
        check("RESULT: OK" in (dest / "_last_sync.txt").read_text(), "_last_sync.txt records the result")

        code, out = pull("--config", str(config))
        check(code == 0 and "0 copied, 4 already up to date" in out, "second run copies nothing")

        FILES["F3"] = ("ROOT", "LAB1-PC_2026-12-17.csv", b"a,b\n5,6\n" * 90, "2026-12-17T21:00:00Z", False)
        del FILES["F1"]
        code, out = pull("--config", str(config))
        check(code == 0 and "1 copied" in out and (dest / "LAB1-PC_2026-12-17.csv").stat().st_size == 720,
              "a file that grew is copied again")
        check((dest / "LAB1-PC_2026-12-15.csv").exists(), "a file removed from OneDrive stays in the destination")

        code, out = pull("--link", SHARE, "--dest", str(dest))
        check(code == 0 and "0 copied" in out, "the short sharing link works as well as the browser address")

        STATE["token_ok"] = False
        code, out = pull("--config", str(config))
        check(code == 1 and "FAILED  step 1" in out, "a refused token fails with the step named")
        check("FAILED" in (dest / "_last_sync.txt").read_text(), "the failure is recorded in _last_sync.txt")
        STATE["token_ok"] = True

        code, out = pull("--link", "https://1drv.ms/f/c/other/Nope", "--dest", str(dest))
        check(code == 1 and "step 2" in out, "a wrong link fails at step 2")
        code, out = pull("--config", str(config), "--dest", str(Path(tmp) / "missing"))
        check(code == 1 and "does not exist" in out, "a missing destination folder is refused, not created")

    sys.path.insert(0, str(HERE))
    import plistlib
    import onedrive_pull as m
    agent = m.launch_agent("/usr/bin/python3", Path("/a/onedrive_pull.py"), Path("/a/c.json"),
                           Path("/l/x.log"), 7, 30)
    back = plistlib.loads(plistlib.dumps(agent))
    check(back["StartCalendarInterval"] == {"Hour": 7, "Minute": 30} and back["ProgramArguments"][1] == "/a/onedrive_pull.py",
          "the daily-run definition is valid")
    print("ALL PASSED")


if __name__ == "__main__":
    main()
