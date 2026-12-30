# Insta360 Pro — Web Dashboard

An unofficial, single-file web control panel for the **Insta360 Pro / Pro 1** camera
(6-lens 8K rig). It runs **on the camera itself** — Python 3 standard library only,
no install, no root modifications, no internet required. Open it from any browser
on the camera's Wi-Fi.

![Dashboard](docs/screenshot.png)

## Why

The Insta360 Pro is a remarkable but ageing 360° rig whose official desktop
software has been abandoned. This dashboard turns the camera into a
self-contained field instrument: shoot, calibrate, monitor and **stitch
in-camera** — all from a phone or laptop browser, in **nynorsk or English**.

## Features

| Area | What you get |
|---|---|
| 📸 Capture | 8K photo, burst, video, timelapse (interval + locked long exposure), single-lens view of all 6 fisheyes |
| 🌌 Night sky | True manual shutter 1–30 s + ISO, one-tap "night sky" calibration scenarios, BLC (black-level) calibration, auto-calibration routine that meters and picks the best set for the room |
| 🧵 **Stitch box** | Queues **RAW (DNG) stitching on the camera's own Tegra engine** — ~40 s per image straight to `stitch/` on the SD card. Reverse-engineered protocol, see [docs/PROTOCOL.md](docs/PROTOCOL.md) |
| 🦉 Monitoring | Low-framerate motion watch: recognises person / animal / bird / vehicle **on-device, offline**, shoots a panorama per event |
| 🗂 Media | Browse, preview and delete `PIC_`/`VID_` folders, SD format (typed confirmation), storage speed test, USB/SD switch |
| 🔭 Diagnostics | IMU level (live), geometry check, gyro calibration, clock/RTC sync, system info, power off |
| 🛡 Safety | One session at a time (409 handling), automatic return to AUTO, "sikring" that pauses OSC spam after repeated errors |
| 🌐 i18n | Nynorsk (default) and English, switchable in the header — including server-generated messages |

## Requirements

* Insta360 Pro (firmware 2.x) — should also work on Pro 1; not tested on Pro 2 / Titan
* The camera's built-in Python 3 service must be reachable (the dashboard uses
  the camera's own `:20000` HTTP/OSC controller over loopback)

## Installation

Copy `app.py` to the camera and run it:

```bash
# one-off (camera at 10.0.0.1 in AP mode, or its LAN address)
ssh root@<camera-ip> 'mkdir -p /opt/dashboard'
scp app.py root@<camera-ip>:/opt/dashboard/app.py

# start it on the camera (TZ string is POSIX-form; the chroot has no tzdata)
ssh root@<camera-ip> 'setsid nohup env TZ=CET-1CEST,M3.5.0,M10.5.0/3 PORT=8090 \
  python3 /opt/dashboard/app.py >/var/log/dashboard.log 2>&1 </dev/null &'
```

Then open `http://<camera-ip>:8090/`.

> **Tip:** the camera drops the `/tmp` directory the flask service expects after
> a reboot — if file uploads fail with `uploadexception`, `nsenter -t1 -m mkdir -p /tmp`
> first (see [docs/PROTOCOL.md](docs/PROTOCOL.md)).

## The stitch box (in a hurry)

1. Flip the camera's mode button until the OLED shows *waiting for stitching tasks*
2. Press **🧵 Stitch all on the card**
3. Each un-stitched `PIC_` folder becomes a 7680×3840 RAW DNG under `stitch/` (~40 s each;
   already stitched folders are skipped)
4. **⏏ Exit stitch mode** returns the camera to recording over the network (entering
   the mode still requires the physical button — the firmware gate allows only that)
5. **🗑 Delete stitched files** clears `stitch/` after download (verified empty; needs
   stitch mode off)

Downloading stitched files: the `📥 stitch/` link in the status line (or the camera's
built-in file index on port 8000).

Note: Insta360's manual claims the Stitching Box does not support RAW. **It does** —
the firmware ships a `file_raw_stitcher` and the task queue accepts DNG folders.
Details and the full message format: [docs/PROTOCOL.md](docs/PROTOCOL.md).

## Repo layout

```
app.py              the whole dashboard (server + embedded single-page UI)
docs/PROTOCOL.md    reverse-engineered camera endpoints (OSC + stitch queue)
docs/screenshot.png what you get
```

## Disclaimer

Unofficial project. Not affiliated with Insta360. Uses only the camera's public-ish
HTTP interfaces; still, poking a camera's guts is at your own risk. MIT licensed.

## Contributing

PRs welcome — especially for Pro 2 / Titan firmware variants and more languages
(the translation table is a single `DICT` in `app.py`).
