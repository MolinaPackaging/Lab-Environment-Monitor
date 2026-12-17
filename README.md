# Lab Environment Monitor

Logs temperature and humidity from the chambers and rooms of the CPULD labs and
shows them on the lab PC as a dashboard meant to be read from across the room:

- a banner at the top: **ALL 3 NORMAL**, or how many points are out of range or
  not reading;
- one tile per point, with large readings, its setpoint, what is happening in it
  (a note you write, plus "Profile running" read from the F4T), the last 24 hours
  as trend lines, and the share of that time it stayed in range. A tile that is
  fine stays plain; its top strip turns yellow when out of range and pink when
  the device stops answering, each with its own mark (triangle, crossed square);
- click a tile for its full chart over 1, 24 or 48 hours; it returns to the
  overview by itself after a few minutes;
- a **Settings** screen for everything in the settings file;
- a light look for a desk PC and a dark one for a wall screen, chosen in the
  settings and switched on the spot with the **Dark** / **Light** button.

The look follows the CPULD design system (Virginia Tech colours: a maroon band,
burnt orange for small marks, Hokie Stone text). The program carries its own
copy of the Rubik font in `fonts/` (SIL Open Font License, `fonts/OFL.txt`),
used only by the program and never installed on the PC.

The devices are never put on the university network. Each one is cabled
directly to a lab PC, and that PC writes one CSV file per day. A copy of each
file can go to a OneDrive folder so a dashboard elsewhere can read all labs.

## Installing on a lab PC

No Python and no installer are needed.

1. Open **Releases** on this repository and download the zip for the lab,
   for example `LabMonitor-lab1-v0.6.0.zip`.
2. Unzip it to a folder on the PC, for example `C:\LabMonitor`.
3. Double-click `LabMonitor.exe`.

The zip holds the program and that lab's settings file, so there is nothing to
configure by hand. `READ ME FIRST.txt` inside the zip covers start-up at
sign-in and updating.

The PC also needs a fixed address on the cable that goes to the devices (see
[Network addresses](#network-addresses)). Changing that usually needs an
administrator, once per PC.

## How deployment is kept standard

- **One program for every PC.** `lab_monitor.py` is the same everywhere.
- **One starting settings file per lab**, kept here in `configs/`. Each release
  zips the program with each of them, for setting up a PC.
- **After that, each PC keeps its own settings**, changed with the Settings
  screen (saving keeps the previous file as `.bak`). An update replaces only
  `LabMonitor.exe`. When a PC's settings change for good, copy its
  `lab_monitor_config.json` back into `configs/` so a rebuilt PC gets them.
- **Adding a PC** means adding one file to `configs/`.

| Settings file | PC | Reads |
|---|---|---|
| `configs/lab1.json` | Lab 1 PC | Chamber 1 (reach-in), Chamber 2 (walk-in) |
| `configs/corrugated-lab.json` | Corrugated Lab PC | Corrugated Lab room |

## Publishing a new version

1. Change `__version__` near the top of `lab_monitor.py`.
2. Either push a tag with the same number (`v0.6.1`), or open the **Actions**
   tab, choose **Build the Windows program**, press **Run workflow** and tick
   **Publish**.

The workflow tests the source against simulated devices, packages
`LabMonitor.exe`, runs the same tests against the packaged program, and only
then publishes the zips. A failed test means no release.

## Devices

| Device | `driver` | Connection | Checked on the real device |
|---|---|---|---|
| Tenney walk-in, Synergy Quattro controller | `quattro` | Ethernet, port 5000 | Yes |
| Tenney TC30 reach-in, Watlow F4T controller | `f4t` | Ethernet, port 5025 | Yes |
| Omega iTHX-SD | `ithx` | Ethernet, port 2000 | Yes |
| Vaisala TMP1 on the Vaisala USB adapter | `vaisala` | USB | Yes on a Mac, not yet on Windows |

The program only sends read requests. It cannot change a setpoint, a profile,
a unit or a calibration on any device.

## Network addresses

The devices use private addresses that exist only on the cable between the
device and the PC.

| Device | Address | Mask set on the device |
|---|---|---|
| Chamber 2 (walk-in) | 10.10.1.3 | 255.255.255.0 |
| Chamber 1 (reach-in) | 10.10.1.8 | 255.0.0.0 |
| Omega iTHX-SD | 192.168.1.200 | not recorded |

The Lab 1 PC reaches each chamber through its own USB Ethernet adapter. Both
chambers sit in the same 10.10.1.x range, so the two adapters get different
masks to tell the PC which cable leads to which chamber:

| Adapter cabled to | PC address | Mask | Gateway / DNS |
|---|---|---|---|
| Chamber 2 (walk-in) | 10.10.1.6 | 255.255.255.248 | leave empty |
| Chamber 1 (reach-in) | 10.10.1.100 | 255.255.255.0 | leave empty |

The narrow mask covers only 10.10.1.0 to 10.10.1.7, which includes the walk-in
(.3) and not the reach-in (.8). These are the settings both chambers were read
with from one computer. If the two adapters are swapped, neither chamber
answers.

## Settings file

```json
{
  "title": "Lab Environment Monitor - Lab 1",
  "data_dir": "data",
  "sync_dir": "",
  "sync_minutes": 5,
  "default_hours": 24,
  "fullscreen": false,
  "theme": "light",
  "points": [
    {
      "name": "Chamber 2 (walk-in)",
      "device": "Tenney walk-in, Synergy Quattro",
      "driver": "quattro",
      "host": "10.10.1.3",
      "port": 5000,
      "interval_s": 30,
      "tolerances": {"temperature": 1.0, "relative_humidity": 2.0}
    }
  ]
}
```

- `data_dir`: where the daily files go. A plain name means a folder beside the
  program.
- `sync_dir`: a second folder (for example in OneDrive) that receives a copy
  every `sync_minutes`. Empty means no copy. `~` stands for the user's home
  folder, so one value can work on every PC.
- `tolerances`: for a chamber, the allowed distance from the controller's own
  setpoint. The card shows "Out of range" outside it.
- `targets`: for a room or a sensor with no setpoint, a fixed target, written
  as `{"temperature": {"target": 23.0, "tolerance": 1.0}}`.
- `optional`: `true` for a probe that is only plugged in sometimes. It shows
  "Not connected" instead of a fault.
- `decimals`: decimals shown and logged for that point (default 1).
- `activity`: what is happening in that chamber, shown on its tile.

Settings for the display as a whole:

- `theme`: `light` (default) or `dark`, for a screen read from across the room.
- `notice`: a line shown under the title, for everyone in the room.
- `overview_after_min`: minutes without use before a chart goes back to the
  overview (default 3, 0 for never).
- `tile_hours`: hours of history in each tile's trend lines (default 24).

## Data files

One file per PC per day, named `<pc-name>_<YYYY-MM-DD>.csv`:

```
timestamp_utc,timestamp_local,location,device,sensor,quantity,value,unit
2026-12-15T20:38:13Z,2026-12-15 15:38:13,Chamber 1 (reach-in),"Tenney TC30, Watlow F4T",chamber,temperature,23.0,degC
```

Quantities: `temperature`, `relative_humidity`, `dew_point`,
`temperature_setpoint`, `relative_humidity_setpoint`.

## Getting the data off the lab PCs

The lab PCs use a general login, so no personal account is signed in on them.
Each PC's OneDrive app is signed in to a generic account that holds only the
monitoring folder, and the program's "copy data to folder" setting points there.

`tools/onedrive_pull.py` then copies that folder to wherever the data should
live (for example a SharePoint library synced to your computer). It reads the
folder through an "anyone with the link can view" link, so nothing from the
generic account is stored on your computer.

```
python3 tools/onedrive_pull.py --check              list the shared folder, copy nothing
python3 tools/onedrive_pull.py                      copy new and changed files
python3 tools/onedrive_pull.py --install-daily 07:30    run every day (Mac)
```

Settings go in `onedrive_pull_config.json` beside the script:

```json
{"share_link": "<the sharing link>", "destination": "<folder to copy into>"}
```

- Keep that file out of this repository (it is in `.gitignore`): the link opens
  the folder to anyone who has it.
- The tool never deletes: a file removed from OneDrive stays in the destination.
- Each run writes its result to `_last_sync.txt` in the destination.
- Microsoft does not document this way of reading a personal sharing link, so it
  can stop working without notice. The output names the step that failed.
- `python3 tests/test_onedrive_pull.py` tests it against a pretend OneDrive.

## Check tools

`tools/` holds small read-only scripts for bringing up a new device. Each
prints what it finds and saves it to `data/<name>_check.txt`.

| Script | For |
|---|---|
| `quattro_check.py` | Synergy Quattro controller |
| `f4t_check.py` | Watlow F4T controller |
| `ithx_reader.py` | Omega iTHX-SD |
| `tmp1_check.py` | Vaisala TMP1 on its USB adapter |
| `net_check.sh` | macOS: why a device is not reachable |

## Running from source

```
python -m pip install -r requirements.txt
python lab_monitor.py --demo                      preview with simulated data, every state
python lab_monitor.py --config configs/lab1.json
python tests/run_tests.py
```

On a Mac the Vaisala USB adapter has no driver, so the program talks to it
directly. That needs `python -m pip install -r requirements-mac.txt`.
