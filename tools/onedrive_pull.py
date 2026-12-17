#!/usr/bin/env python3
"""Copy the lab PCs' data files from a shared OneDrive folder to a folder here.

The lab PCs save their daily files to a generic personal OneDrive account.
That account shares one folder with an "anyone with the link" link. This
script reads the folder through that link, without signing in to anything,
and copies new or changed files into a local folder (for example a
SharePoint library synced to this computer).

    python3 onedrive_pull.py --check            list what is in the shared folder
    python3 onedrive_pull.py                    copy new and changed files
    python3 onedrive_pull.py --install-daily 07:30    run by itself every day (Mac)
    python3 onedrive_pull.py --uninstall        stop the daily run

Settings are in onedrive_pull_config.json beside this script:
    {"share_link": "<the sharing link>", "destination": "<folder to copy into>"}

It only reads from OneDrive and only adds or replaces files in the
destination. It never deletes anything in either place.

Note: Microsoft does not document this way of reading a personal sharing
link. It is what the OneDrive web page itself does for a visitor, and it
can change without notice. If it stops working, the output says at which
step, and "_last_sync.txt" in the destination shows the last result.
Standard library only.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

__version__ = "0.1.0"

CONFIG_NAME = "onedrive_pull_config.json"
STATUS_NAME = "_last_sync.txt"
LABEL = "edu.vt.cpuld.labmonitor-pull"
# The app id the OneDrive web page uses for visitors who are not signed in.
VISITOR_APP_ID = "5cbed6ac-a083-4e14-b191-b4ba07653de2"
TOKEN_URL = os.environ.get("LABPULL_TOKEN_URL", "https://api-badgerp.svc.ms/v1.0/token")
API_BASES = [b for b in os.environ.get(
    "LABPULL_API_BASES",
    "https://my.microsoftpersonalcontent.com/_api/v2.0,https://api.onedrive.com/v1.0").split(",") if b]
USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
DOWNLOAD_KEYS = ("@content.downloadUrl", "@microsoft.graph.downloadUrl")
MAX_DEPTH = 5

LINES: list[str] = []


def say(text: str = "") -> None:
    print(text, flush=True)
    LINES.append(text)


class PullError(Exception):
    pass


# ----------------------------------------------------------------------- HTTP
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def http(url: str, headers: dict | None = None, data: bytes | None = None,
         follow: bool = True, timeout: float = 40.0):
    """Returns (status, headers, body). Never raises for an HTTP error status."""
    request = urllib.request.Request(url, data=data, headers={"User-Agent": USER_AGENT,
                                                              **(headers or {})})
    opener = urllib.request.build_opener() if follow else urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=timeout) as reply:
            return reply.status, reply.headers, reply.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read()
    except (urllib.error.URLError, OSError) as exc:
        raise PullError(f"cannot reach {urllib.parse.urlsplit(url).netloc}: "
                        f"{getattr(exc, 'reason', exc)}") from None


def api_get(url: str, token: str):
    status, _headers, body = http(url, {"Authorization": f"Badger {token}",
                                        "Prefer": "autoredeem",
                                        "Accept": "application/json"})
    try:
        parsed = json.loads(body.decode("utf-8", "replace")) if body else {}
    except ValueError:
        parsed = {"_text": body[:200].decode("utf-8", "replace")}
    return status, parsed


def error_text(status: int, parsed: dict) -> str:
    error = parsed.get("error") if isinstance(parsed, dict) else None
    if isinstance(error, dict):
        return f"{status} {error.get('code', '')}: {str(error.get('message', ''))[:140]}"
    return f"{status} {str(parsed)[:140]}"


# ---------------------------------------------------------------- the sharing link
def b64url(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


def share_ids(link: str) -> list[str]:
    """Ways to name the share to the API, most likely first."""
    ids: list[str] = []
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(link).query)
    redeem = (query.get("redeem") or [""])[0]
    if redeem:                       # an address copied from the browser
        # a "+" in a pasted address arrives here as a space
        ids.append(redeem.replace(" ", "+").replace("+", "-").replace("/", "_").rstrip("="))
        try:
            inner = base64.urlsafe_b64decode(ids[0] + "=" * (-len(ids[0]) % 4)).decode("utf-8")
            ids.append(b64url(inner.split("?")[0]))
        except (ValueError, UnicodeDecodeError):
            pass
    else:                            # the short sharing link itself
        ids.append(b64url(link))
        ids.append(b64url(link.split("?")[0]))
    return list(dict.fromkeys("u!" + i for i in ids))


def visitor_token() -> str:
    body = json.dumps({"appId": VISITOR_APP_ID}).encode("ascii")
    last = ""
    for extra in ({}, {"AppId": "1141147648"}):
        status, _headers, raw = http(TOKEN_URL, {"Content-Type": "application/json", **extra}, body)
        try:
            parsed = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            parsed = {}
        token = parsed.get("token") if isinstance(parsed, dict) else None
        if not token and isinstance(parsed, dict):
            token = next((v for v in parsed.values() if isinstance(v, str) and v.startswith("eyJ")), None)
        if status == 200 and token:
            say(f"  visitor token: received (fields: {', '.join(sorted(parsed))})")
            return token
        last = f"{status} {raw[:140].decode('utf-8', 'replace')}"
    raise PullError(f"step 1, visitor token: refused ({last})")


def open_share(link: str, token: str):
    """Returns (api base, share id, the shared folder's item)."""
    tried = []
    for base in API_BASES:
        for sid in share_ids(link):
            status, parsed = api_get(f"{base}/shares/{sid}/driveitem", token)
            host = urllib.parse.urlsplit(base).netloc
            if status == 200 and parsed.get("id"):
                say(f"  shared folder: \"{parsed.get('name', '?')}\" opened through {host}")
                return base, sid, parsed
            tried.append(f"    {host}: {error_text(status, parsed)}")
    raise PullError("step 2, opening the sharing link: refused everywhere\n" + "\n".join(tried))


def children(base: str, token: str, first_urls: list[str]) -> list[dict]:
    last = ""
    for url in first_urls:
        items: list[dict] = []
        while url:
            status, parsed = api_get(url, token)
            if status != 200 or "value" not in parsed:
                last = error_text(status, parsed)
                items = None
                break
            items.extend(parsed["value"])
            url = parsed.get("@odata.nextLink")
        if items is not None:
            return items
    raise PullError(f"step 3, listing the folder: {last}")


def remote_time(text: str) -> float:
    text = re.sub(r"\.\d+", "", text or "").replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return 0.0


def list_files(link: str, token: str):
    """Returns (api base, [file dicts with path, size, mtime, item, drive])."""
    base, sid, root = open_share(link, token)
    drive = (root.get("parentReference") or {}).get("driveId") or str(root["id"]).split("!")[0]
    files: list[dict] = []

    def walk(item_id: str, prefix: str, depth: int, extra_url: list[str]) -> None:
        urls = [f"{base}/drives/{drive}/items/{item_id}/children?$top=200"] + extra_url
        for child in children(base, token, urls):
            name = str(child.get("name", ""))
            if not name or "/" in name or "\\" in name or name in (".", ".."):
                continue
            if "folder" in child:
                if depth < MAX_DEPTH:
                    walk(child["id"], f"{prefix}{name}/", depth + 1, [])
            elif not (name.startswith("~$") or name.endswith((".part", ".tmp"))):
                files.append({"path": prefix + name, "size": int(child.get("size", -1)),
                              "mtime": remote_time(child.get("lastModifiedDateTime", "")),
                              "item": child, "drive": drive})

    walk(root["id"], "", 0, [f"{base}/shares/{sid}/driveitem/children?$top=200"])
    files.sort(key=lambda f: f["path"])
    return base, files


# ------------------------------------------------------------------- copying
def download_url(base: str, token: str, entry: dict) -> str:
    item = entry["item"]
    for key in DOWNLOAD_KEYS:
        if item.get(key):
            return item[key]
    item_url = f"{base}/drives/{entry['drive']}/items/{item['id']}"
    status, parsed = api_get(item_url, token)
    for key in DOWNLOAD_KEYS:
        if status == 200 and parsed.get(key):
            return parsed[key]
    status, headers, _body = http(item_url + "/content", {"Authorization": f"Badger {token}",
                                                         "Prefer": "autoredeem"}, follow=False)
    if status in (301, 302, 303, 307, 308) and headers.get("Location"):
        return headers["Location"]
    raise PullError(f"step 4, no download address for {entry['path']} ({status})")


def needs_copy(entry: dict, target: Path) -> bool:
    try:
        stat = target.stat()
    except OSError:
        return True
    if entry["size"] >= 0 and stat.st_size != entry["size"]:
        return True
    return bool(entry["mtime"]) and abs(stat.st_mtime - entry["mtime"]) > 2.0


def copy_file(base: str, token: str, entry: dict, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(target.name + ".part")
    request = urllib.request.Request(download_url(base, token, entry),
                                     headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=120) as reply, open(part, "wb") as handle:
            shutil.copyfileobj(reply, handle, 256 * 1024)
    except (urllib.error.URLError, OSError) as exc:
        part.unlink(missing_ok=True)
        raise PullError(f"step 4, downloading {entry['path']}: {exc}") from None
    got = part.stat().st_size
    if entry["size"] >= 0 and got != entry["size"]:
        # a file being written while we read it can differ; keep it, the next run fixes it
        say(f"    note: {entry['path']} is {got} bytes, the folder listed {entry['size']}")
    os.replace(part, target)
    if entry["mtime"]:
        os.utime(target, (entry["mtime"], entry["mtime"]))


def run(link: str, destination: Path | None, check_only: bool) -> int:
    say(f"OneDrive pull v{__version__}  {datetime.now():%Y-%m-%d %H:%M:%S}")
    token = visitor_token()
    base, files = list_files(link, token)
    total = sum(max(f["size"], 0) for f in files)
    say(f"  files in the shared folder: {len(files)}  ({total / 1e6:.1f} MB)")
    if check_only:
        for entry in files[-15:]:
            when = datetime.fromtimestamp(entry["mtime"]).strftime("%Y-%m-%d %H:%M") if entry["mtime"] else "?"
            say(f"    {entry['path']}   {entry['size']} bytes   changed {when}")
        if len(files) > 15:
            say(f"    (showing the last 15 of {len(files)})")
        say("RESULT: CHECK OK, nothing was copied")
        return 0
    copied = 0
    for entry in files:
        target = destination / entry["path"]
        if needs_copy(entry, target):
            copy_file(base, token, entry, target)
            copied += 1
            say(f"    copied {entry['path']}")
    say(f"RESULT: OK  {len(files)} files checked, {copied} copied, "
        f"{len(files) - copied} already up to date")
    return 0


# ------------------------------------------------------------------ daily run
def launch_agent(python: str, script: Path, config: Path, log: Path, hour: int, minute: int) -> dict:
    return {"Label": LABEL,
            "ProgramArguments": [python, str(script), "--config", str(config)],
            "StartCalendarInterval": {"Hour": hour, "Minute": minute},
            "RunAtLoad": True,
            "StandardOutPath": str(log), "StandardErrorPath": str(log)}


def install_daily(when: str, config_path: Path) -> int:
    if sys.platform != "darwin":
        raise PullError("--install-daily is for a Mac. On Windows use Task Scheduler.")
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", when)
    if not match or int(match[1]) > 23 or int(match[2]) > 59:
        raise PullError("give the time as HH:MM, for example 07:30")
    home = Path.home()
    folder = home / "Library" / "Application Support" / "LabMonitorPull"
    folder.mkdir(parents=True, exist_ok=True)
    script = folder / "onedrive_pull.py"       # a copy outside OneDrive, so the
    shutil.copyfile(Path(__file__).resolve(), script)     # daily run does not depend on it
    shutil.copyfile(config_path, folder / CONFIG_NAME)
    log = home / "Library" / "Logs" / "LabMonitorPull.log"
    plist = home / "Library" / "LaunchAgents" / f"{LABEL}.plist"
    plist.parent.mkdir(parents=True, exist_ok=True)
    with open(plist, "wb") as handle:
        plistlib.dump(launch_agent(sys.executable, script, folder / CONFIG_NAME, log,
                                   int(match[1]), int(match[2])), handle)
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], capture_output=True)
    done = subprocess.run(["launchctl", "bootstrap", domain, str(plist)],
                          capture_output=True, text=True)
    if done.returncode != 0:
        raise PullError(f"could not start the daily run: {done.stderr.strip()}")
    print(f"Installed. It runs every day at {when}, and once now.\n"
          f"  program copy: {folder}\n  log: {log}\n"
          f"To change the link or folder later, edit the settings and run --install-daily again.")
    return 0


def uninstall() -> int:
    plist = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], capture_output=True)
    plist.unlink(missing_ok=True)
    print("The daily run is removed. Copied files are left where they are.")
    return 0


# ----------------------------------------------------------------------- main
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--config", default=None)
    parser.add_argument("--link", default=None, help="sharing link (instead of the settings file)")
    parser.add_argument("--dest", default=None, help="destination folder (instead of the settings file)")
    parser.add_argument("--check", action="store_true", help="list the shared folder, copy nothing")
    parser.add_argument("--install-daily", metavar="HH:MM")
    parser.add_argument("--uninstall", action="store_true")
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args(argv)

    config_path = Path(args.config) if args.config else Path(__file__).resolve().with_name(CONFIG_NAME)
    config = {}
    if config_path.exists():
        config = json.loads(config_path.read_text(encoding="utf-8"))
    link = args.link or config.get("share_link", "")
    dest_text = args.dest or config.get("destination", "")
    destination = Path(dest_text).expanduser() if dest_text else None
    code = 1
    try:
        if args.uninstall:
            return uninstall()
        if not link:
            raise PullError(f"no sharing link: put it in {config_path.name} or use --link")
        if args.install_daily:
            if not config_path.exists() or not destination:
                raise PullError(f"{config_path.name} needs share_link and destination first")
            return install_daily(args.install_daily, config_path)
        if not args.check:
            if destination is None:
                raise PullError(f"no destination folder: put it in {config_path.name} or use --dest")
            if not destination.is_dir():
                raise PullError(f"the destination folder does not exist: {destination}")
        code = run(link, destination, args.check)
    except PullError as exc:
        say(f"RESULT: FAILED  {exc}")
    except Exception as exc:                       # keep a record whatever goes wrong
        say(f"RESULT: FAILED  unexpected {type(exc).__name__}: {exc}")
    if destination is not None and destination.is_dir() and not args.check:
        try:
            (destination / STATUS_NAME).write_text("\n".join(LINES) + "\n", encoding="utf-8")
        except OSError as exc:
            print(f"(could not write {STATUS_NAME}: {exc})")
    return code


if __name__ == "__main__":
    sys.exit(main())
