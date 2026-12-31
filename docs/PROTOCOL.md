# Reverse-engineered camera interfaces (Insta360 Pro, fw 2.x)

Everything below was discovered live and verified against a real camera.
The camera runs an Ubuntu chroot (`/data/ubuntu`) with an Android host;
the HTTP service on `:20000` is a Python 3.5 Flask app
(`/system/python/prog/ws_src/control_center.py`).

## Endpoints

| URL | Purpose |
|---|---|
| `POST http://<cam>:20000/osc/commands/execute` | Normal OSC commands (`_takePicture`, `_setOptions`, `_getSettings`, `_startShell`, …). Requires a connected session (`camera._connect` first; one session at a time) |
| `POST http://<cam>:20000/osc/commands/stitch` | **Stitch-box queue** — no session needed, only that stitch mode is ON |
| `GET  http://<cam>:20000/osc/state` | Live state (storage entries, mode) |
| `POST http://<cam>:20000/api/upload` | Push a file into `/data/uploads` (multipart, field `file`) |
| `GET  http://<cam>:8000/<abs/path>` | Mongoose file index/download of anything visible to the Android host, incl. `/mnt/media_rw/<SD>/…` |

## Stitch box

Enter the mode physically (mode button → OLED shows *"waiting stitching tasks"*).
While on, normal capture/OSC sessions are force-disconnected.

Commands (name only — the queue lives in the native `camerad` process, fed
through a FIFO by the Flask layer):

```
stitcher.add_task  delete_task  start_task  stop_task  update_task
stitcher.query_task  query_task_list  start_task_list  stop_task_list
stitcher.start_stitching_box  stop_stitching_box  task_stats_ (notification)
```

`query_task_list` works with no parameters and returns
`{"results": {"list": [{"state": …, "parameters": …}, …]}, "state": "done"}`.

### `add_task` payload (proven live)

`parameters` is a **list** of task objects:

```json
{
  "name": "stitcher.add_task",
  "parameters": [{
    "input":  {"path": "/mnt/media_rw/<VOL>/PIC_2026_12_29_23_13_22"},
    "uuid":   "0F4C1B2E-…-UPPERCASE",
    "output": {"fileSizeKB": 0,
               "image": {"width": 7680, "height": 3840},
               "file":  "/mnt/media_rw/<VOL>/stitch/PIC_2026_12_29_23_13_22_cam.dng"},
    "state":  "pending",
    "gyro":   {"enable": false},
    "blend":  {"mode": "3d_top_left", "calibration": {"captureTime": 0}}
  }]
}
```

Then `{"name": "stitcher.start_task_list"}`. Poll `stitcher.query_task_list` —
task `state` moves through pending → … → `finish`. A night 6×DNG pano took
**~40 s** on the Tegra engine and produced a valid 7680×3840 RAW DNG
(≈59 MB) written into `stitch/` (created automatically).

Notes:

* ⚠ `blend.mode: "3d_top_left"` (taken from the historic jobs) produces an
  **over-under stereo pair**, not a single 2D equirect. For normal photos use
  `"mode": "normal"` (pending verification against firmware) or omit `blend`.
  The camera's Stitcher app exposes 2D modes; only historic 3D jobs used
  `3d_top_left`.
* The official manual says Stitching Box "only supports … photos (except for Raw)".
  **Outdated** — the firmware contains `file_raw_stitcher.cpp` and stitches DNG
  folders happily. Historic camera logs show previous owners doing exactly this.
* `blend.mode` `"3d_top_left"` was taken verbatim from the camera's own log
  archaeology and produced a correct equirectangular for a 4:3 6-lens pano.
  Other modes exist; custom calibration can be fed via an `offset` field
  (factory `offset_pano_4_3` string).
* `gyro.enable: true` is available for horizon-locking (gyro.dat sits next to
  the DNGs).
* **Remote mode toggle:** entering stitch mode is NOT possible over the
  network: the stitch portal itself gates on the mode flag (chicken-and-egg),
  and no route bypasses the gate. Two clean captures while the button was
  pressed showed the OLED-key FIFO (`/data/fifo_write_client`) carries NO
  traffic for stitch-mode presses — the emulation theory is dead.
  `stitcher.stop_stitching_box` via the portal stops the stitching ENGINE
  (native `done`, tasks stop), but the on-camera screen is owned by
  `pro_service`, which does not follow it: the display may keep showing the
  stitch view until the physical button is pressed.
* **Ops — ws_src recovery:** the Flask service (`python3.5 ws_src`, cwd
  `/system/python/prog`, port 20000) does NOT auto-restart if killed, and a
  long `SIGSTOP` froze its accept loop permanently (process alive, listener
  gone). Manual relaunch that works:
  `nsenter -t1 -m sh -c 'cd /system/python/prog && setsid python3.5 ws_src > /data/ws_src_restart.log 2>&1 &'`
  with PATH including `/system/python/usr/local/bin`. After restart
  `_stitchMode` = False regardless of the native box state.
* Error `code -410` from the stitch portal = message-level parse reject, i.e.
  wrong envelope — not a parameter complaint.
* Error `code -413 "operation not allowed in this state"` also means the box
  is not running — map both to "mode off" in clients.

## Misc firmware gotchas

* Uploading fails with `{"state":"uploadexception"}` after a reboot: the Android
  host's `/tmp` is gone — recreate: `nsenter -t1 -m mkdir -p /tmp`.
* SSH lands in a minimal Android root; for the chroot's tools use
  `nsenter -t1 -m /system/python/usr/local/bin/python3.5 /data/uploads/x.py`
  (`ls`/`find` are not on PATH in PID-1's namespace).
* The firmware Python is 3.5: **non-ASCII output crashes** (`UnicodeEncodeError`),
  and no `_` digit separators — keep probe scripts plain ASCII.
* Message log: `/data/media/0/camera_log/log*` records every FIFO message
  verbatim — including historic `add_task` traffic from previous owners.
