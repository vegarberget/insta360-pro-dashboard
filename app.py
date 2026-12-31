#!/usr/bin/env python3
"""Insta360 Pro — fullt styringspanel på kameraet (Ubuntu-chroot, port 8090).

Alle innstillinger/egenskaper kameraet faktisk godtar (bevist fra kameraets egen
logg + officiell ProCameraApi-dokumentasjon) vises som styrelandsmål. Sensorer fra /osc/state.

SIKKERHET:
  - Kun hvitelistede property/verdi-par sendes (feil format = -411 = kan låse stacken).
  - Sikringer: 3 OSC-feil innen 90 s -> 180 s pause på all kommunikasjon.
  - Én OSC-klient: slipper sesjonen etter 120 s idle (mobilappen får plassen).
  - Delt preview-regnskap: bildeparametre (krever preview ifw fw 2.5.4) starter
    ikke stopper ikke en pågående livestrøm.

LESING (fw 2.5.4, probing 2026-12-22):
  getOptions virker: stabilization, stabilization_cfg, flicker, panoAudio,
    audio_gain, fanless, logo, video_fragment, blc_state, depthMap,
    rtStablization, supportedFunctions.
  Bildeparametre (aaa_mode, wb, iso_value, shutter_value, iso_cap, ev_bias,
    brightness, contrast, saturation, sharpness) finnes BARE via getImageParam,
    som krever preview/live (-413 ellers).
"""
import collections
import json
import os
import socket
import socketserver
import subprocess
import threading
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler

OSC = "http://127.0.0.1:20000"
RTMP = "rtmp://127.0.0.1/live/preview"
BOUNDARY = "hermesframe"
IDLE_SLIPP = 120
FOT = "GMT+01:00"

PREVIEW_PARAMS = {  # VERIFISERT: objekter (ikke lister), mode/mime obligatorisk
    "origin": {"width": 1920, "height": 1440, "framerate": 30,
               "bitrate": 20480, "mime": "h264"},
    "stiching": {"mode": "pano", "width": 3840, "height": 1920,
                 "framerate": 30, "bitrate": 10240, "mime": "h264"},
    "stabilization": False,
}

# VERIFISERT 23.12.26 mot lensemodulen (avlesning + kvitt/bilete): berre denne
# payloaden (2022-appens originale: map:flat + audio) held eksponeringsstacken
# ÅPEN — shutter_value/iso_value/long_shutter skrivast med code:true og
# stadfestast av getImageParam. 3840x1920-panoen over låser modularen (-462).
EKSPO_PREVIEW = {
    "audio": {"sampleFormat": "s16", "bitrate": 128, "samplerate": 48000,
              "channelLayout": "stereo", "mime": "aac"},
    "origin": {"logMode": 0, "height": 1440, "framerate": 30, "width": 1920,
               "bitrate": 15000, "mime": "h264", "saveOrigin": False},
    "stabilization": True,
    "stiching": {"mode": "pano", "height": 960, "framerate": 30, "width": 1920,
                 "bitrate": 1000, "map": "flat", "mime": "h264"},
}
# {open: eksponeringspreview står opp, lang: long_shutter (sek), iso: iso_value}
_manuell = {"open": False, "lang": -1, "short": -1, "iso": 6, "avlest": {}}
_rec = {"on": False}  # server-side REC-sporing (nettlesaren åleine veit ikkje meir)
_manuell_lås = threading.Lock()

# --- payloader VERIFISERT fra Pilot-appens egen trafikk i /sdcard/camera_log ---
REC_PAYLOAD = {
    "audio": {"samplerate": 48000, "mime": "aac", "channelLayout": "stereo",
              "bitrate": 128, "sampleFormat": "s16"},
    "fileOverride": False, "storageSpeedTest": False,
    "origin": {"logMode": 0, "width": 3840, "saveOrigin": True, "hdr": False,
               "mime": "h264", "framerate": 30, "height": 2160, "bitrate": 40960},
    "stabilization": False,
}
# Nivellrec: same struktur, men 4 Mbps i staden for 40 — ~8 s måling blir
# ~25 MB i staden for ~250 MB. Godteken av fastvaren 30.12 (test A); opphav
# -411 kom av 1920x1080@2fps-kombinasjonen, IKKJE bitrate-feltet.
NIVELL_REC_PAYLOAD = {
    "audio": {"samplerate": 48000, "mime": "aac", "channelLayout": "stereo",
              "bitrate": 128, "sampleFormat": "s16"},
    "fileOverride": False, "storageSpeedTest": False,
    "origin": {"logMode": 0, "width": 3840, "saveOrigin": True, "hdr": False,
               "mime": "h264", "framerate": 30, "height": 2160, "bitrate": 4096},
    "stabilization": False,
}
LIVE_PAYLOAD = {  # appens nøyaktige startLive — se strømmen på rtmp://<ip>:1935/live/live
    "stiching": {"_liveUrl": "rtmp://127.0.0.1/live/live", "mime": "h264",
                 "fileSave": False, "framerate": 24, "height": 3840,
                 "bitrate": 30000, "format": "rtmp", "mode": "3d_top_left",
                 "liveOnHdmi": False, "width": 3840},
    "autoConnect": {"enable": True, "interval": 1000, "count": -1},
    "origin": {"mime": "h264", "saveOrigin": False, "framerate": 24,
               "height": 1440, "bitrate": 20000, "width": 1920},
    "audio": {"mime": "aac", "channelLayout": "stereo", "samplerate": 48000,
              "bitrate": 128, "sampleFormat": "s16"},
}
PIC_STITCH = {"mode": "pano", "mime": "jpeg", "width": 7680, "height": 3840,
              "map": "equirectangular", "algorithm": "opticalFlow"}
PIC_ORIGIN = {"mime": "jpeg", "width": 4000, "height": 3000, "saveOrigin": True}
# RAW (DNG per linse): ProCameraApi seier origin.mime "raw" ER tillate, men
# da SKAL stiching-parameteren UTelatast ("if origin.mime is raw, you should
# not set stiching param"). 23.12 krasja kameraet da vi sende raw STING med
# stiching — -411 + OSC-død. piksel_payload() er einaste lovlege veg.
FMT_FIL = "/opt/dashboard/format.json"
def _fmt_hent():
    try:
        m = json.load(open(FMT_FIL)).get("mime", "jpeg")
        return m if m in ("jpeg", "raw") else "jpeg"
    except Exception:
        return "jpeg"
_fmt = {"mime": _fmt_hent()}
def piksel_payload(delay=0):
    if _fmt["mime"] == "raw":
        return {"origin": {"mime": "raw", "width": 4000, "height": 3000,
                           "saveOrigin": True}, "delay": delay}
    return {"origin": PIC_ORIGIN, "stiching": PIC_STITCH, "delay": delay}

ISO_TAB = [(1, "100"), (2, "125"), (3, "160"), (4, "200"), (5, "250"), (6, "320"),
           (7, "400"), (8, "500"), (9, "640"), (10, "800"), (11, "1000"),
           (12, "1250"), (13, "1600"), (14, "2000"), (15, "2500"), (16, "3200"),
           (17, "4000"), (18, "5000"), (19, "6400")]
SHUT_TAB = [(1, "2s"), (4, "1s"), (7, "1/2s"), (9, "1/3s"), (10, "1/4s"),
            (11, "1/5s"), (13, "1/8s"), (14, "1/10s"), (16, "1/15s"),
            (17, "1/20s"), (18, "1/25s"), (19, "1/30s"), (20, "1/40s"),
            (21, "1/50s"), (22, "1/60s"), (23, "1/80s"), (24, "1/100s"),
            (25, "1/120s"), (26, "1/160s"), (27, "1/200s"), (28, "1/240s"),
            (29, "1/320s"), (30, "1/400s"), (31, "1/500s"), (32, "1/640s"),
            (33, "1/800s"), (34, "1/1000s"), (35, "1/1250s"), (36, "1/1600s"),
            (37, "1/2000s"), (38, "1/2500s"), (39, "1/3200s"), (40, "1/4000s"),
            (41, "1/5000s"), (42, "1/6400s"), (43, "1/8000s")]

# ------------------------- kontrollskjema (SET er bevist) ---------------------
GRUPPER = [
    {"navn": "Eksponering", "poster": [
        {"p": "aaa_mode", "label": "3A-modus", "type": "select",
         "opts": [[1, "Auto"], [0, "Manuell"], [2, "WDR"],
                  [3, "Shitter-førsteprioritet"], [4, "ISO-førsteprioritet"]]},
        {"p": "ev_bias", "label": "Eksponeringskomp.", "type": "range",
         "min": -255, "max": 255},
        {"p": "iso_value", "label": "ISO (manuell)", "type": "select",
         "opts": list(ISO_TAB)},
        {"p": "shutter_value", "label": "Lukker (manuell)", "type": "select",
         "opts": list(SHUT_TAB)},
        {"p": "long_shutter", "label": "Lang lukker (1-30 s)", "type": "select",
         "opts": [[-1, "Av (auto/kort)"]] + [[k, str(k) + " s"] for k in range(1, 31)]},
        {"p": "iso_cap", "label": "ISO-grense (auto)", "type": "select",
         "opts": [[0, "Ubegrenset"]] + ISO_TAB},
    ]},
    {"navn": "Bildekvalitet", "poster": [
        {"p": "brightness", "label": "Lysstyrke", "type": "range",
         "min": -255, "max": 255},
        {"p": "contrast", "label": "Kontrast", "type": "range",
         "min": 0, "max": 255},
        {"p": "saturation", "label": "Mettning", "type": "range",
         "min": 0, "max": 255},
        {"p": "sharpness", "label": "Skarphet", "type": "range",
         "min": 0, "max": 6},
    ]},
    {"navn": "Hvitbalanse og lys", "poster": [
        {"p": "wb", "label": "Hvitbalanse", "type": "select",
         "opts": [[0, "Auto"], [1, "2700 K"], [6, "3200 K"], [2, "4000 K"],
                  [3, "5000 K"], [4, "6500 K"], [5, "7500 K"]]},
        {"p": "flicker", "label": "Antiflikker", "type": "select",
         "opts": [[0, "Av"], [1, "50 Hz"], [2, "60 Hz"]]},
    ]},
    {"navn": "Lyd og søyming", "poster": [
        {"p": "panoAudio", "label": "Panorama-lyd", "type": "select",
         "opts": [[0, "Av"], [1, "På"], [2, "På + bland i søydd bilde"]]},
        {"p": "audio_gain", "label": "Mikrofonforsterkning", "type": "range",
         "min": 0, "max": 100},
        {"p": "stabilization", "label": "Stabilisering", "type": "bool"},
        {"p": "stabilization_cfg", "label": "Stabiliseringsprofil",
         "type": "select", "opts": [[0, "Standard"], [1, "Aggressiv"]]},
    ]},
    {"navn": "System", "poster": [
        {"p": "fanless", "label": "Vifteløs modus", "type": "toggle"},
        {"p": "logo", "label": "Logo-vannmerke", "type": "toggle"},
        {"p": "video_fragment", "label": "Del opp opptaksfiler",
         "type": "toggle"},
    ]},
]
# egenskaper hvor getImageParam er eneste lesevei (krever preview)
BILDEPARAM = ["aaa_mode", "wb", "iso_value", "shutter_value", "iso_cap",
              "ev_bias", "brightness", "contrast", "saturation", "sharpness"]
GO_LESBARE = ["stabilization", "stabilization_cfg", "flicker", "panoAudio",
              "audio_gain", "fanless", "logo", "video_fragment"]
LES_BARE = ["blc_state", "depthMap", "supportedFunctions"]
VERDI = {post["p"]: post for g in GRUPPER for post in g["poster"]}

# --------------------------------- OSC-kjerne ---------------------------------
_lock = threading.Lock()
_conn = {"fp": None, "last_hb": 0.0, "last_use": 0.0}
RING = collections.deque(maxlen=80)
_feiltid = collections.deque(maxlen=10)
_sikring_til = [0.0]
_state_cache = {"raw": {}, "save_path": "", "entries": []}
_cfg_cache = {"t": 0.0, "values": {}, "les_bare": {}}

# delt preview-regnskap (livestrøm + bildeparameter-henting)
_preview = {"ref": 0, "live": False, "siste_stopp": 0.0}   # live = ffmpeg-strøm aktiv
_preview_lås = threading.Lock()


def logg(tekst):
    stamp = time.strftime("%H:%M:%S")
    RING.appendleft(f"[{stamp}] {tekst}")
    print(f"[{stamp}] {tekst}", flush=True)


def _post(name, params=None, fp=None, timeout=20):
    body = {"name": name}
    if params is not None:
        body["parameters"] = params
    headers = {"Content-Type": "application/json"}
    if fp:
        headers["Fingerprint"] = fp
    req = urllib.request.Request(OSC + "/osc/commands/execute",
                                 data=json.dumps(body).encode(), headers=headers)
    return json.loads(urllib.request.urlopen(req, timeout=timeout).read())


def ensure_conn():
    with _lock:
        now = time.time()
        if _conn["fp"] and now - _conn["last_hb"] < 5:
            try:
                urllib.request.urlopen(urllib.request.Request(
                    OSC + "/osc/state", headers={"Fingerprint": _conn["fp"]}),
                    timeout=3).read()
                _conn["last_hb"] = now
                return _conn["fp"]
            except Exception:
                pass
        tm = time.localtime()
        hw = "%02d%02d%02d%02d%04d.00" % (tm.tm_mon, tm.tm_mday, tm.tm_hour,
                                          tm.tm_min, tm.tm_year)
        try:
            res = _post("camera._connect", {"hw_time": hw, "time_zone": FOT},
                        timeout=10)
            _conn["fp"] = res["results"]["Fingerprint"]
            _conn["last_hb"] = now
        except Exception as e:
            _conn["fp"] = None
            logg(f"OSC connect feilet (mobilappen inne?): {str(e)[:70]}")
        return _conn["fp"]


def heartbeat_loop():
    while True:
        time.sleep(1.0)
        with _lock:
            if not _conn["fp"]:
                continue
            # manuell eksponering / timelapse = langvarig økt: preview og
            # bilete-DØR om sesjonen sleppst (observert 23.12) — hold live
            if time.time() - _conn["last_use"] > IDLE_SLIPP and \
               not _manuell["open"] and not _tl.get("gang"):
                try:
                    _post("camera._disconnect", None, _conn["fp"], timeout=5)
                    logg("gikk ut av OSC-sesjonen (idle) — mobilappen kan ta den")
                except Exception:
                    pass
                _conn["fp"] = None
                continue
            try:
                urllib.request.urlopen(urllib.request.Request(
                    OSC + "/osc/state", headers={"Fingerprint": _conn["fp"]}),
                    timeout=2).read()
                _conn["last_hb"] = time.time()
            except Exception:
                _conn["fp"] = None


def sikring_er_aktiv():
    return time.time() < _sikring_til[0]


def sikring_noter(desc):
    if "not allowed in this state" in (desc or ""):
        return  # ren tilstandsfeil er ufarlig
    now = time.time()
    _feiltid.append(now)
    nylig = [t for t in _feiltid if now - t < 90]
    if len(nylig) >= 3:
        _sikring_til[0] = now + 180
        logg("SIKRING: 3 OSC-feil innen 90 s — pauser all kommunikasjon i 3 min "
             "for å beskytte kameraet mot låsing")


_les_støy = set()  # (namn, feilkode) allereie loggførde for leseprobing


def osc_send(name, params=None, timeout=20, sonde=False):
    """sonde=True: forventa-kan-feile-oppdrag (t.d. payload-probing) — feil
    tel IKKJE mot Sikring og loggast berre ei gong per feilkode."""
    if sikring_er_aktiv():
        return {"state": "error", "error": {
            "code": "SIKRING",
            "description": "styringa pausear 3 min etter flere kamerafeil "
            "(til kl. " + time.strftime("%H:%M", time.localtime(_sikring_til[0]))
            + ") — prøv igjen da"}}
    fp = ensure_conn()
    _conn["last_use"] = time.time()
    if not fp:
        return {"state": "error", "error": {"description": "kan ikke koble til OSC"}}
    LES = ("_getOptions", "_getImageParam", "_queryState")
    try:
        r = _post("camera." + name, params, fp, timeout)
        if r.get("state") == "error":
            e = r.get("error") or {}
            if not sonde and not name.startswith(LES):
                sikring_noter(e.get("description", ""))
                logg(f"FEIL {name}: {e.get('code')} {e.get('description')}")
            elif sonde:
                kode = (name, e.get("code"))
                if kode not in _les_støy:
                    _les_støy.add(kode)
                    logg(f"FEIL {name}: {e.get('code')} {e.get('description')}"
                         " — sonde, tel ikkje mot sikring")
            else:
                # leseprobing mot ukjende eigenskapar er venta (-411/-413 i
                # fw 2.5.4) — loggast berre fyrste gong per feilkode
                kode = (name, e.get("code"))
                if kode not in _les_støy:
                    _les_støy.add(kode)
                    logg(f"FEIL {name}: {e.get('code')} {e.get('description')}"
                         " — kjennest frå før, gjentekast ikkje i loggen")
        return r
    except Exception as e:
        _conn["fp"] = None
        if not sonde and not name.startswith(LES):
            sikring_noter(str(e))
        return {"state": "error", "error": {"description": str(e)[:140]}}


def preview_ta():
    """Øk preview-referanse; starter preview første gang (90 s timeout).
    Settletid 6 s etter forrige stopp — rykkar-og-hopp-mønster irriterte stacken."""
    with _preview_lås:
        if _preview["ref"] == 0:
            vente = 6.0 - (time.time() - _preview["siste_stopp"])
            if vente > 0 and _preview["siste_stopp"]:
                time.sleep(vente)
            r = osc_send("_startPreview", PREVIEW_PARAMS, timeout=90)
            if (r.get("results") or {}).get("_previewUrl") is None:
                # adoptasjon: kameraet allereie i preview tilstand (t.d. etter
                # at dashboard-prosessen vart drepen) — stogg, pust, start på nytt
                osc_send("_stopPreview", {}, timeout=20)
                time.sleep(7)
                r = osc_send("_startPreview", PREVIEW_PARAMS, timeout=90)
                if (r.get("results") or {}).get("_previewUrl") is None:
                    return False
        _preview["ref"] += 1
        return True


def preview_slepp():
    with _preview_lås:
        _preview["ref"] = max(0, _preview["ref"] - 1)
        if _preview["ref"] == 0 and not _preview["live"]:
            osc_send("_stopPreview", {}, timeout=40)
            _preview["siste_stopp"] = time.time()


def cache_bildeparam(r):
    """Sk riv verdiar frå getImageParam ned i config-cacheen — panelet under
    Innstillinger skal spegle reell tilstand (og kalibrerte verdiar)."""
    d = (r.get("results") or {}) if isinstance(r, dict) else {}
    for k in ("iso_value", "long_shutter", "shutter_value", "wb", "aaa_mode",
              "ev_bias", "brightness", "contrast", "saturation", "sharpness"):
        if d.get(k) is not None:
            _cfg_cache["values"][k] = d[k]
    _cfg_cache["t"] = time.time()


def manuell_opne(iso=6, lang=8, shutter=None):
    """Opne eksponeringsvennleg preview (EKSPO_PREVIEW) og skriv manuelle
    verdiar. VERIFISERT 23.12: shutter/iso/long blir ALDRI aksepterte i
    3840x1920-panopreview eller idle (-462/-413) — berre med denne payloaden.
    Returnerer (status_kode, svar). Krev at LIVE/linser er stoppa."""
    with _manuell_lås:
        try:
            if not _manuell["open"]:
                vente = 6.0 - (time.time() - _preview["siste_stopp"])
                if vente > 0 and _preview["siste_stopp"]:
                    time.sleep(vente)
                r = osc_send("_startPreview", EKSPO_PREVIEW, timeout=90)
                if (r.get("results") or {}).get("_previewUrl") is None:
                    return 502, {"error": "eksponerings-preview kom ikkje i gang: %s"
                                 % str((r.get("error") or {}).get("code"))}
                _manuell["open"] = True
            elif ((shutter and int(lang) <= 0 and _manuell.get("lang", 0) > 0)
                  or (int(lang) > 0 and _manuell.get("short", 0) > 0)):
                # Fast: firmware nektar å nullstille long_shutter midt i åppen
                # preview (23.12) — lang↔kort-byte krev ny økt.
                osc_send("_stopPreview", {}, timeout=40)
                _preview["siste_stopp"] = time.time()
                _manuell.update(open=False, lang=-1, short=-1)
                time.sleep(6.0)
                r = osc_send("_startPreview", EKSPO_PREVIEW, timeout=90)
                if (r.get("results") or {}).get("_previewUrl") is None:
                    return 502, {"error": "omstart av preview for kort lukar "
                                          "feila: %s" % str((r.get("error") or {}).get("code"))}
                _manuell["open"] = True
            steg = []
            longdel = ([("long_shutter", int(lang))] if int(lang) > 0 else
                       ([("long_shutter", -1)] if shutter and _manuell.get("lang", 0) > 0
                        else []))
            for p, v in [("aaa_mode", 0), ("iso_value", int(iso))] + longdel + (
                    [("shutter_value", int(shutter))] if shutter else []):
                r = osc_send("_setOptions", {"property": p, "value": int(v)},
                             timeout=25)
                kst = r.get("state") or str((r.get("error") or {}).get("code"))
                steg.append("%s=%s: %s" % (p, v, kst))
                if kst != "done":
                    return 502, {"error": "skriv avvist", "steg": steg}
                time.sleep(1.0)
            r = osc_send("_getImageParam", None, timeout=20)
            d = r.get("results") or {}
            _manuell["lang"] = int(lang)
            _manuell["short"] = int(shutter) if shutter else -1
            _manuell["iso"] = int(iso)
            _manuell["avlest"] = {k: d.get(k) for k in
                                  ("shutter_value", "iso_value", "aaa_mode",
                                   "long_shutter", "wb")}
            cache_bildeparam(r)
            logg("Manuell eksponering: %s | avlest %s" % (
                " | ".join(steg), json.dumps(_manuell["avlest"])))
            return 200, {"melding": "manuell eksponering aktiv",
                         "avlest": _manuell["avlest"]}
        except Exception as e:  # int-parsing/osc-overraskingar: lås sleppar alltid
            return 500, {"error": "manuell_opne krasja: %s" % str(e)[:120]}


def manuell_lukk():
    """Attende til auto og lukk eksponeringspreviewa. Alltid trygt å kalle."""
    with _manuell_lås:
        if _manuell["open"]:
            osc_send("_setOptions", {"property": "aaa_mode", "value": 1}, timeout=20)
            osc_send("_setOptions", {"property": "ev_bias", "value": 0}, timeout=20)
            osc_send("_setOptions", {"property": "long_shutter", "value": -1}, timeout=20)
            osc_send("_setOptions", {"property": "shutter_value", "value": 43},
                     timeout=20)  # 43 = OFF (auto styrer igjen)
            osc_send("_setOptions", {"property": "wb", "value": 0}, timeout=20)
            osc_send("_stopPreview", {}, timeout=40)
            _preview["siste_stopp"] = time.time()
            _manuell.update(open=False, lang=-1, short=-1, avlest={})
            logg("Manuell eksponering lukka — auto attende")


def vent_async(seq, navn, timeout=180):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            fp = ensure_conn()
            if fp:
                st = json.loads(urllib.request.urlopen(urllib.request.Request(
                    OSC + "/osc/state", headers={"Fingerprint": fp}),
                    timeout=4).read())
                if seq in st.get("state", {}).get("_idRes", []):
                    r = osc_send("_getResult", {"list_ids": [seq]}, timeout=30)
                    res = r.get("results", {})
                    logg(f"{navn} ferdig: {json.dumps(res, ensure_ascii=False)[:260]}")
                    return
        except Exception:
            pass
        time.sleep(1)
    logg(f"{navn}: ventetidsutløp ({timeout} s)")


# ------------------------------- Nivå -----------------------------------------
# gyro.dat: 64-byte postar: [f64 reservert, f64 epoch, 3×f64 gyro rad/s,
# 3×f64 accel g]. Fila veks LIVE under opptak (målt 2026-12-30: nytt data
# for ~2. sekund), så helninga her er "no" under innspeling — elles sist
# opptak. SD-kortet er berre nåbart via kameraets eiga filtenar (mongoose
# :8000 på loopback); chroota ser ikkje /mnt/media_rw. Helning = vinkel
# mellom tyngdevektor og z-aksen (vinkelrett på linseringa). |g| ligg
# ~8 % høgt (utdatert IMU-kalibrering) — vektoren normaliserast før
# vinkel, så skaleringsfeilen går ut.
import math as _math

_nivell = {"t": 0.0, "data": None}

def _http_henta(url, slutt=None, timeout=6):
    """GET via loopback-filtenara. slutt=N -> last N siste byte. Mongoose 6.6
    ignorerer suffix-range (`bytes=-N`) men stykker pent på `a-b` — total-
    lengd får vi gratis i Content-Range frå eit 0-0-oppdrag. Bytes/None."""
    if not slutt:
        try:
            return urllib.request.urlopen(url, timeout=timeout).read()
        except Exception:
            return None
    total = None
    try:
        rq = urllib.request.Request(url, headers={"Range": "bytes=0-0"})
        with urllib.request.urlopen(rq, timeout=timeout) as r:
            cr = r.headers.get("Content-Range") or ""
            total = int(cr.rsplit("/", 1)[-1]) if "/" in cr else len(r.read())
    except Exception:
        return None
    a = max(0, total - slutt)
    try:
        rq = urllib.request.Request(url, headers={"Range": "bytes=%d-%d" % (a, total - 1)})
        med = urllib.request.urlopen(rq, timeout=timeout).read()
        return med[-slutt:] if len(med) > slutt else med
    except Exception:
        return None

def gyro_siste_aks(filurl, tal=480):
    """Siste `tal` heile postar frå gyro.dat som (ax, ay, az); None ved for lite."""
    rad = _http_henta(filurl, slutt=tal * 64 + 64)
    if not rad:
        return None
    n = len(rad) // 64
    if n < 30:
        return None
    rad = rad[len(rad) - n * 64:]          # hakka hode -> juster mot postkant
    ut = []
    for i in range(0, len(rad), 64):
        f = __import__("struct").unpack_from("<8d", rad, i)[5:8]
        if all(-3.0 < x < 3.0 for x in f):
            ut.append(f)
    return ut if len(ut) >= 30 else None

def nyaste_gyrofil():
    """(url, mappenamn) for nyaste PIC_/VID_-mappe med gyro.dat, via
    filtenara. Sorterar på mappa sitt tidsstempel i namnet."""
    import re as _re2
    try:
        html = urllib.request.urlopen("http://127.0.0.1:8000/mnt/media_rw/",
                                      timeout=8).read().decode("utf-8", "replace")
        volum = _re2.findall(r'href="([0-9A-Fa-f]{4}-[0-9A-Fa-f]{4})/"', html)
    except Exception:
        volum = []
    for vol in volum[:1]:
        try:
            html = urllib.request.urlopen("http://127.0.0.1:8000/mnt/media_rw/%s/" % vol,
                                          timeout=8).read().decode("utf-8", "replace")
            mapper = _re2.findall(r'href="((?:PIC|VID)_[0-9_]+)/"', html)
        except Exception:
            continue
        for mappe in sorted(mapper, reverse=True)[:4]:
            url = "http://127.0.0.1:8000/mnt/media_rw/%s/%s/gyro.dat" % (vol, mappe)
            if _http_henta(url, slutt=64) is not None:
                return url, mappe
    return None, None

def _http_storlek(url):
    """Content-Length på gyro.dat (HEAD; fallback via Range-bad). None ved feil."""
    try:
        rq = urllib.request.Request(url, method="HEAD")
        with urllib.request.urlopen(rq, timeout=6) as r:
            cl = r.headers.get("Content-Length")
            if cl:
                return int(cl)
    except Exception:
        pass
    try:
        rq = urllib.request.Request(url, headers={"Range": "bytes=0-0"})
        with urllib.request.urlopen(rq, timeout=6) as r:
            cr = r.headers.get("Content-Range") or ""
            if "/" in cr:
                return int(cr.split("/")[-1])
    except Exception:
        pass
    return None

def nivell():
    """Serverside-buffer maks 2 s (polling på /api/status går kvar 2. sekund).
    'levande' = gyro-fila veks mellom to økter (uavhengig av OSC-tilstand)."""
    no = time.time()
    if no - _nivell["t"] < 2:
        return _nivell["data"]
    data = None
    url, mappe = nyaste_gyrofil()
    if url:
        aks = gyro_siste_aks(url)
        if aks:
            mx = sum(a[0] for a in aks) / len(aks)
            my = sum(a[1] for a in aks) / len(aks)
            mz = sum(a[2] for a in aks) / len(aks)
            lengd = _math.sqrt(mx * mx + my * my + mz * mz) or 1.0
            helning = _math.degrees(_math.acos(max(-1.0, min(1.0, abs(mz) / lengd))))
            retning = (_math.degrees(_math.atan2(my, mx)) + 180.0) % 360.0
            storlek = _http_storlek(url)
            levande = (storlek is not None and _nivell.get("storlek") is not None
                       and _nivell.get("mappe") == mappe and storlek > _nivell["storlek"])
            _nivell["storlek"] = storlek
            _nivell["mappe"] = mappe
            data = {"grader": round(helning, 2), "retning": round(retning),
                    "provar": len(aks), "mappe": mappe, "levande": bool(levande)}
    else:
        _nivell["storlek"] = None
    # Live-måling (IMU-direct) gjeld til ny fangst lagar ei anna mappe
    lv = _nivell_live
    if lv["data"] is not None and lv["for"] == mappe:
        data = lv["data"]
    _nivell["t"] = no
    _nivell["data"] = data
    return data

def nivell_mal_loop(nyaste_for):
    """MåleBILETE er allereie sendt av utfor(). Ventar på ny PIC_-mappe med
    gyro.dat, les av og loggar. (Einskild bilete skriv gyro.dat slik som
    video — målt på alle 23 nattektypane 29.12.)"""
    mål = None
    for _ in range(30):                     # max ~90 s på eksponering+syting
        time.sleep(3)
        _nivell["t"] = 0.0
        url, mappe = nyaste_gyrofil()
        if mappe and mappe != nyaste_for:
            mål = nivell()
            if mål:
                break
    if mål:
        logg("Nivå målt: %.1f° (retning %s°) — kjelde %s"
             % (mål["grader"], mål["retning"], mål["mappe"]))
    else:
        logg("Nivåmåling: feila å lesa gyrodata frå måle bilete")


_nivell_live = {"data": None, "for": None}

def nivell_live():
    """Måling UTAN media: /system/bin/gyro_calibration + libgyro3.0 opnar
    IMU-bussen direkte i idle (målt 30.12: raw accel_short ~160 Hz, stemmar
    med gyro.dat til grada). Skriv til /data/local/tmp som mongoose tenar.
    _startShell er same kanal som media-slettinga brukar."""
    r = osc_send("_startShell", {"cmd":
        "LD_PRELOAD=/system/lib64/libgyro3.0.so timeout 6 gyro_calibration 2>/dev/null"
        " | grep -oE 'accel_short 0x[0-9a-f]+ 0x[0-9a-f]+ 0x[0-9a-f]+'"
        " | tail -400 > /data/local/tmp/acc_tail.txt; sync"}, timeout=25)
    time.sleep(9)
    try:
        body = urllib.request.urlopen(
            "http://127.0.0.1:8000/data/local/tmp/acc_tail.txt", timeout=8
        ).read().decode("ascii", "replace")
    except Exception as e:
        logg("Nivå-live: feila å henta målefila (%s)" % str(e)[:60])
        return None
    def s16(h):
        v = int(h, 16)
        return v - 0x10000 if v >= 0x8000 else v
    xs = ys = zs = 0.0
    n = 0
    for line in body.splitlines():
        p = line.split()
        if len(p) == 4 and p[0] == "accel_short":
            try:
                ax, ay, az = (s16(h) for h in p[1:])
            except ValueError:
                continue
            # Sanity: rått register kan lesast midt-i-oppdatering og gi
            # akse-triplar roterte heile 90° (målt 30.12: 2/10 prøver).
            # Kameraet er nær nivellert -> tyngda må ligga på +z, |g| ~1.
            vabs = (ax * ax + ay * ay + az * az) ** 0.5
            if not (12000 < vabs < 22000) or az < 0.7 * vabs:
                continue
            xs += ax; ys += ay; zs += az; n += 1
    if n < 6:
        logg("Nivå-live: for få gyldige prøver (%s) — måla ein gong til" % n)
        return None
    mx, my, mz = xs / n, ys / n, zs / n
    lengd = _math.sqrt(mx * mx + my * my + mz * mz) or 1.0
    helning = _math.degrees(_math.acos(max(-1.0, min(1.0, abs(mz) / lengd))))
    retning = (_math.degrees(_math.atan2(my, mx)) + 180.0) % 360.0
    _, mappe = nyaste_gyrofil()
    data = {"grader": round(helning, 2), "retning": round(retning),
            "provar": n, "mappe": "IMU-live", "levande": False}
    _nivell_live["data"] = data
    _nivell_live["for"] = mappe      # gjeld til ny fangst lagar ny mappe
    logg("Nivå målt (IMU live): %.1f° (retning %s°)" % (helning, retning))
    return data


def geo_sjekk():
    """Fabrikkgeometri for alle 6 linser (camera._getOffset, oppdaga i
    firmware-loggen 30.12). Verdien = posisjon + rotasjon per linse per format.
    Samanlikna med lagra referanse -> oppdagar linser som har flyttat seg
    etter støt. Referanse: /data/local/tmp (overlever omstart)."""
    import hashlib
    r = osc_send("_getOffset", {"type": 0}, timeout=20)
    res = r.get("results") or {}
    off = res.get("offset_pano_4_3")
    if r.get("state") != "done" or not off:
        return {"error": "fastvaren svarte ikkje på _getOffset: %s" % r.get("state")}
    h = hashlib.sha256(off.encode()).hexdigest()[:12]
    ref_fil = "/opt/dashboard/geo_ref.json"   # dashboard-eg, overlever omstart
    ref = None
    try:
        ref = json.load(open(ref_fil)).get("hash")
    except Exception:
        pass
    if ref is None:
        try:
            with open(ref_fil, "w") as fh:
                json.dump({"hash": h, "tid": time.strftime("%Y-%m-%d %H:%M"),
                           "offset_pano_4_3": off,
                           "offset_pano_16_9": res.get("offset_pano_16_9")}, fh)
            logg("Geometri: ny referanse lagra (hash %s)" % h)
            return {"status": "referanse lagret", "hash": h}
        except Exception as e:
            return {"status": "?", "hash": h, "melding": "ref ikkje lagrar: %s" % str(e)[:60]}
    if ref == h:
        return {"status": "uendra", "hash": h}
    logg("GEOMETRI ENDRA: ref %s -> no %s (linse kan ha flyttat seg!)" % (ref, h))
    return {"status": "ENDRA!", "hash": h, "referanse": ref}

# ------------------------------- status/sensorer ------------------------------
GPS_TXT = {0: "ingen enhet", 1: "ingen posisjon", 2: "2D", 3: "3D"}
MIC_TXT = {0: "ingen", 1: "innebygd", 2: "3,5 mm", 3: "USB", -1: "ukjent"}


def state():
    out = {"ok": False, "fw": "2.5.4", "sikring": sikring_er_aktiv(),
           "kalib_gang": _kalib["gang"]}
    fp = ensure_conn()
    if fp:
        try:
            s = json.loads(urllib.request.urlopen(urllib.request.Request(
                OSC + "/osc/state", headers={"Fingerprint": fp}), timeout=4).read())
            st = s.get("state", {})
            batt = st.get("_battery", {})
            cam = st.get("_cam_state", 0)
            snd = st.get("_snd_state", {})
            left = st.get("_left_info", {})
            ext = st.get("_external_dev", {})
            out.update({
                "ok": True,
                "battery": batt.get("battery_level"),
                "charging": bool(batt.get("battery_charge")),
                "cam_state": {0: "hviler", 1: "opptak", 2: "forhåndsvisning",
                              4: "live"}.get(cam, f"maske {cam}"),
                "gps": st.get("_gps_state"),
                "gps_txt": GPS_TXT.get(st.get("_gps_state"), "–"),
                "fan_level": st.get("fan_level"),
                "mic": snd.get("dev_name") or MIC_TXT.get(snd.get("type"), "–"),
                "mic_type": MIC_TXT.get(snd.get("type"), "–"),
                "mic_spatial": bool(snd.get("is_spatial")),
                "rec_left_sec": left.get("_rec_left_sec"),
                "tl_count": st.get("_tl_info", {}).get("tl_count"),
                "nivell": nivell(),
                "save_path": ext.get("save_path"),
                "entries": [
                    {"path": e, "name": e} if isinstance(e, str) else {
                        "path": e.get("path", ""), "name": e.get("name", ""),
                        "type": e.get("type"), "free": e.get("free"),
                        "total": e.get("total"), "test": e.get("test")}
                    for e in ext.get("entries", [])],
                "preview": _preview["ref"],
            })
            _state_cache.update({"raw": st, "save_path": ext.get("save_path", ""),
                                 "entries": ext.get("entries", [])})
            _conn["last_use"] = time.time()
        except Exception as e:
            _conn["fp"] = None
            out["error"] = str(e)[:100]
    try:
        df = subprocess.run(["df", "-B1", "--output=avail", "/"],
                            capture_output=True, text=True, timeout=5)
        out["storage_free"] = int(df.stdout.strip().splitlines()[-1])
    except Exception:
        pass
    return out


def hent_config(fersk=False, med_bilde=False):
    """Stillbar-verdier: getOptions der det virker; gjerne + getImageParam
    (krever preview — kaldes bare når caller tillater det eller preview løper)."""
    now = time.time()
    cache = _cfg_cache
    if not fersk and now - cache["t"] < 30 and cache["values"]:
        return cache
    verd, lb = dict(cache["values"]), dict(cache["les_bare"])
    for p in GO_LESBARE + LES_BARE:
        r = osc_send("_getOptions", {"property": p}, timeout=8)
        v = (r.get("results") or {}).get("value")
        if r.get("state") == "done":
            (verd if p in GO_LESBARE else lb)[p] = v
    need_bilde = [p for p in BILDEPARAM if p not in verd]
    if med_bilde and (need_bilde or "getImageParam" not in str(cache.get("_kilde", ""))):
        eier = False
        if _preview["ref"] > 0:
            ok_preview = True
        elif med_bilde == "auto":
            ok_preview = False
        else:
            ok_preview = preview_ta()
            eier = ok_preview
        if ok_preview:
            r = osc_send("_getImageParam", None, timeout=30)
            res = r.get("results") or {}
            for p in BILDEPARAM:
                if p in res:
                    verd[p] = res[p]
            if res:
                cache["_kilde"] = "getImageParam"
        if eier:
            preview_slepp()
    cache.update({"t": time.time(), "values": verd, "les_bare": lb})
    return cache


# ----------------------------------- LIVE -------------------------------------
_live = {"proc": None}
_live_lock = threading.Lock()
_lens = {"proc": None}
_lens_lock = threading.Lock()


def _send_json(handler, code, obj):
    data = json.dumps(obj, ensure_ascii=False).encode()
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)


def serve_mjpeg(handler):
    if _tl["gang"]:
        _send_json(handler, 409, {"error": "timelapse køyrer — LIVE sperra (øydelegger serien)"})
        return
    if _manuell["open"]:
        _send_json(handler, 409, {"error": "manuell eksponering open — trykk ☀️ Auto først"})
        return
    """Live 360-forhåndsvisning: ffmpeg mpjpeg videresendes RÅTT."""
    with _live_lock:
        if _live["proc"] is not None:
            _send_json(handler, 409, {"error": "live opptatt av annen klient"})
            return
        if not preview_ta():
            _send_json(handler, 502, {"error": "preview kom ikke i gang"})
            return
        with _preview_lås:
            _preview["live"] = True
        _live["proc"] = subprocess.Popen(
            ["ffmpeg", "-loglevel", "error", "-i", RTMP,
             "-map", "0:v:0", "-vf", "scale=1920:-2", "-r", "5", "-q:v", "12",
             "-f", "mpjpeg", "-boundary_tag", BOUNDARY, "pipe:1"],
            stdout=subprocess.PIPE, bufsize=0)
    handler.send_response(200)
    handler.send_header("Content-Type",
                        "multipart/x-mixed-replace;boundary=" + BOUNDARY)
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Connection", "close")
    handler.end_headers()
    try:
        while True:
            chunk = _live["proc"].stdout.read(4096)
            if not chunk:
                break
            handler.wfile.write(chunk)
            handler.wfile.flush()
    except (BrokenPipeError, ConnectionResetError, OSError):
        pass
    finally:
        with _live_lock:
            if _live["proc"]:
                _live["proc"].kill()
                _live["proc"] = None
        with _preview_lås:
            _preview["live"] = False
        preview_slepp()


def serve_lens(handler, lens):
    """Enkeltlinse-vising: projiserer fram retninga frå panorama-previewen med
    ffmpeg v360 (fastvarens origin live-modus er øydelagd i 2.5.4: KeyError på
    'stiching'). Linse 1-4 = veggretningar, 5 = tak, 6 = golv.
    Bruk dekketest for endeleg kalibrering av kven som er kven."""
    if _tl["gang"]:
        _send_json(handler, 409, {"error": "timelapse køyrer — linsevising sperra"})
        return
    if _manuell["open"]:
        _send_json(handler, 409, {"error": "manuell eksponering open — trykk ☀️ Auto først"})
        return
    retningar = {1: (0, 0), 2: (90, 0), 3: (180, 0), 4: (-90, 0), 5: (0, 89), 6: (0, -89)}
    yaw, pitch = retningar[lens]
    with _lens_lock:
        if _lens["proc"] is not None:
            _send_json(handler, 409, {"error": "linsevisning opptatt av annan klient"})
            return
        if sikring_er_aktiv():
            _send_json(handler, 503, {"error": "sikring aktiv — vent nokre min"})
            return
        if not preview_ta():
            _send_json(handler, 502, {"error": "preview kom ikkje i gang"})
            return
        _lens["proc"] = subprocess.Popen(
            ["ffmpeg", "-loglevel", "error", "-i", RTMP,
             "-vf", ("v360=input=e:output=flat:w=1280:h=720:h_fov=110:v_fov=75"
                     ":yaw=%d:pitch=%d" % (yaw, pitch)),
             "-r", "8", "-q:v", "10",
             "-f", "mpjpeg", "-boundary_tag", BOUNDARY, "pipe:1"],
            stdout=subprocess.PIPE, bufsize=0)
    handler.send_response(200)
    handler.send_header("Content-Type",
                        "multipart/x-mixed-replace;boundary=" + BOUNDARY)
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Connection", "close")
    handler.end_headers()
    try:
        while True:
            chunk = _lens["proc"].stdout.read(4096)
            if not chunk:
                break
            handler.wfile.write(chunk)
            handler.wfile.flush()
    except (BrokenPipeError, ConnectionResetError, OSError):
        pass
    finally:
        with _lens_lock:
            if _lens["proc"]:
                _lens["proc"].kill()
                _lens["proc"] = None
        preview_slepp()


# ------------------------- overvaking: rørslevarsel + YOLO ---------------------
# 100 % on-device: lågpirs ffmpeg-panorama frå RTMP-previewet → numpy-rørsle-
# differens → pano-snapp → 4 rektangulære v360-crop → yolov8n (COCO) → gruppe
# (person/fugle/dyr/køretøy) → journal på /opt/surveillance.

SURV_DIR = "/opt/surveillance"
SURV_BILDE = SURV_DIR + "/bilete"
SURV_JOURNAL = SURV_DIR + "/hendelser.json"
SURV_CONF_FIL = "/opt/dashboard/surv.json"
SURV_MAKS_HENDELSER = 200
SURV_MØRK_TERSKEL = 12.0  # gråtone 0-255: under = kolmørke → ingen hendelser

_surv = {"traad": None, "stopp": None, "gang": False, "tilstand": "iddande",
         "feil": None, "rammer": 0, "hendingar": 0, "start_t": 0,
         "sens": 0.02, "kuleson": 45, "temp": None, "lys": None,
         "forrige_hendelse": 0}
_surv_lås = threading.Lock()
_yolo = None  # (session, input_navn) — late initialisering

COCO_NAVN = [
    "person","bicycle","car","motorcycle","airplane","bus","train","truck",
    "boat","traffic light","fire hydrant","stop sign","parking meter","bench",
    "bird","cat","dog","horse","sheep","cow","elephant","bear","zebra",
    "giraffe","backpack","umbrella","handbag","tie","suitcase","frisbee","skis",
    "snowboard","sports ball","kite","baseball bat","baseball glove","skateboard",
    "surfboard","tennis racket","bottle","wine glass","cup","fork","knife",
    "spoon","bowl","banana","apple","sandwich","orange","broccoli","carrot",
    "hot dog","pizza","donut","cake","chair","couch","potted plant","bed",
    "dining table","toilet","tv","laptop","mouse","remote","keyboard","cell phone",
    "microwave","oven","toaster","sink","refrigerator","book","clock","vase",
    "scissors","teddy bear","hair drier","toothbrush"]
# class-indeks → overvakingsgruppe
_SURV_GRUPPE = {}
for _i, _n in enumerate(COCO_NAVN):
    if _n == "person":
        _SURV_GRUPPE[_i] = "person"
    elif _n == "bird":
        _SURV_GRUPPE[_i] = "fugle"
    elif _n in ("cat", "dog", "horse", "sheep", "cow", "elephant", "bear",
                "zebra", "giraffe"):
        _SURV_GRUPPE[_i] = "dyr"
    elif _n in ("bicycle", "car", "motorcycle", "airplane", "bus", "train",
                "truck", "boat"):
        _SURV_GRUPPE[_i] = "køretøy"

def surv_conf_hent():
    try:
        d = json.load(open(SURV_CONF_FIL))
        _surv["sens"] = float(d.get("sens", _surv["sens"]))
        _surv["kuleson"] = int(d.get("kuleson", _surv["kuleson"]))
        _surv["foto8k"] = bool(d.get("foto8k", True))
    except Exception:
        pass

def surv_conf_lagre():
    try:
        json.dump({"sens": _surv["sens"], "kuleson": _surv["kuleson"],
                   "foto8k": _surv.get("foto8k", True)},
                  open(SURV_CONF_FIL, "w"))
    except Exception:
        pass

_journal_lås = threading.Lock()

def surv_journal_hent():
    try:
        j = json.load(open(SURV_JOURNAL))
        return j if isinstance(j, list) else []
    except Exception:
        return []

def surv_journal_endre(funksjon):
    """Lås + atomsk skrive-ommarforming. Ved skada fil: IKKJE skriv over —
    ein delvis leseksempel må aldri kunne viske ut heile journalet."""
    with _journal_lås:
        try:
            j = json.load(open(SURV_JOURNAL))
            if not isinstance(j, list):
                raise ValueError("ikkje liste")
        except FileNotFoundError:
            j = []
        except Exception:
            logg("surv journal: skada fil — overskriv IKKJE")
            return None
        j2 = funksjon(list(j))
        try:
            tmp = SURV_JOURNAL + ".tmp"
            with open(tmp, "w") as f:
                json.dump(j2[-SURV_MAKS_HENDELSER:], f, ensure_ascii=False)
            os.replace(tmp, SURV_JOURNAL)
        except Exception as e:
            logg("surv journal feil: %s" % e)
        return j2

def surv_journal_lagre(j):
    """Berre for heiltømming — ellers bruk surv_journal_endre."""
    with _journal_lås:
        try:
            tmp = SURV_JOURNAL + ".tmp"
            with open(tmp, "w") as f:
                json.dump(j[-SURV_MAKS_HENDELSER:], f, ensure_ascii=False)
            os.replace(tmp, SURV_JOURNAL)
        except Exception as e:
            logg("surv journal feil: %s" % e)

def surv_temp():
    """Maks temperatur av dei trufaste Tegra-sensorane (milligrader)."""
    verdi = None
    try:
        for z in os.listdir("/sys/class/thermal"):
            if not z.startswith("thermal_zone"):
                continue
            try:
                type_ = open("/sys/class/thermal/%s/type" % z).read().strip()
                if type_ not in ("CPU-therm", "Tdiode_tegra", "Tboard_tegra",
                                 "GPU-therm"):
                    continue
                t = int(open("/sys/class/thermal/%s/temp" % z).read())
                verdi = t if verdi is None else max(verdi, t)
            except Exception:
                pass
    except Exception:
        pass
    return verdi

def _yolo_init():
    """Lastar yolov8n.onnx éin gong; returnerer (sesjon, input-navn) eller None."""
    global _yolo
    if _yolo is not None:
        return _yolo
    fil = SURV_DIR + "/yolov8n.onnx"
    if not os.path.exists(fil):
        return None
    try:
        import onnxruntime as ort
        so = ort.SessionOptions()
        so.intra_op_num_threads = 2
        s = ort.InferenceSession(fil, so)
        _yolo = (s, s.get_inputs()[0].name)
        logg("overvaking: yolov8n lasta (%d MB)" % (os.path.getsize(fil) // 1024 // 1024))
    except Exception as e:
        logg("overvaking: YOLO kom ikkje i gang: %s" % str(e)[:120])
        _yolo = False
    return _yolo

def _surv_rektangel(pano_jpeg, yaw):
    """Klipper rektangulært synsfelt frå equirectangular-pano (ffmpeg v360)."""
    try:
        r = subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-i", "pipe:0",
             "-vf", ("v360=input=e:output=flat:w=640:h=480:h_fov=110:v_fov=75"
                     ":yaw=%d:pitch=0" % yaw),
             "-frames:v", "1", "-q:v", "3", "-f", "image2pipe",
             "-vcodec", "mjpeg", "pipe:1"],
            input=pano_jpeg, capture_output=True, timeout=15)
        if r.returncode == 0 and r.stdout:
            return r.stdout
    except Exception:
        pass
    return None

def _surv_yolo_bilde(sesjon, inn_navn, jpeg_bytes):
    """Ein rektangulær JPEG-byte → [(gruppe, class_navn, conf)] > 0.30, grov NMS."""
    import io
    import numpy as np
    from PIL import Image
    im = Image.open(io.BytesIO(jpeg_bytes)).convert("RGB")
    # letterbox → 320×320 (ultralytics-standard)
    w, h = im.size
    side = 320
    r = min(side / h, side / w)
    nw, nh = int(w * r), int(h * r)
    canvas = Image.new("RGB", (side, side), (114, 114, 114))
    canvas.paste(im.resize((nw, nh)), ((side - nw) // 2, (side - nh) // 2))
    a = np.asarray(canvas, dtype=np.float32).transpose(2, 0, 1)[None] / 255.0
    o = sesjon.run(None, {inn_navn: a})[0][0]  # [84, 2100]
    conf = o[4:84, :]
    klass = conf.argmax(0)
    beste = conf.max(0)
    treff = []
    for j in np.nonzero(beste > 0.30)[0]:
        k = int(klass[j])
        x1, y1, x2, y2 = o[:4, j]
        treff.append((int(k), float(beste[j]), float(x2 - x1), float(y2 - y1)))
    treff.sort(key=lambda t: -t[1])
    halde = []
    for t in treff:  # grov per-klasse dedup: samme klasse + lik bredd = samme objekt
        dup = any(s[0] == t[0] and abs(s[2] - t[2]) <= 0.15 * max(s[2], t[2], 1)
                  for s in halde)
        if not dup:
            halde.append(t)
    ut = []
    for k, c, bw, bh in halde:
        navn = COCO_NAVN[k] if k < len(COCO_NAVN) else "klasse %d" % k
        gruppe = _SURV_GRUPPE.get(k, "anna")
        ut.append((gruppe, navn, round(c, 3)))
    return ut

def surv_klassifiser(pano_jpeg):
    """Pano-JPEG → beste (gruppe, navn, conf, retning) eller None."""
    y = _yolo_init()
    if not y:
        return None
    sesjon, inn_navn = y
    retningar = {0: "fram", 90: "høgre", 180: "bak", -90: "venstre"}
    beste = None
    for yaw, retning in retningar.items():
        crop = _surv_rektangel(pano_jpeg, yaw)
        if not crop:
            continue
        for t in _surv_yolo_bilde(sesjon, inn_navn, crop):
            # gruppene veg: person > fugle/dyr > køretøy > anna
            vekt = {"person": 4, "fugle": 3, "dyr": 3, "køretøy": 2}.get(t[0], 1)
            score = t[2] * vekt
            if beste is None or score > beste[0]:
                beste = (score, t[0], t[1], t[2], retning)
    if not beste:
        return None
    return {"gruppe": beste[1], "navn": beste[2], "conf": beste[3],
            "retning": beste[4]}

def _surv_tom_mixed(buf):
    """Finn heile JPEG-bilete (SOI→EOI) uavhengig av mpjpeg-grenser. FF D8/FF D9
    kan ikkje oppstå i sjølve scan-dataet (ESC-stuffing), så dette er trygt."""
    ut = []
    pos = 0
    brudd = 0
    while True:
        s = buf.find(b"\xff\xd8\xff", pos)
        if s < 0:
            brudd = max(pos, len(buf) - 64)
            break
        e = buf.find(b"\xff\xd9", s + 3)
        if e < 0:
            brudd = s
            break
        blob = buf[s:e + 2]
        if len(blob) > 2000:
            ut.append(blob)
        pos = e + 2
    return ut, buf[brudd:]

def _surv_fullframe():
    """Hentar eitt fulloppløyst panorarambilete (3840×1920) frå previewen."""
    try:
        r = subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-i", RTMP, "-frames:v", "1",
             "-q:v", "2", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"],
            capture_output=True, timeout=25)
        if r.returncode == 0 and len(r.stdout) > 20000:
            return r.stdout
    except Exception:
        pass
    return None

def surv_8k(hendeles_id):
    """Skyt ordentleg 8K-panorabilde (JPEG, sysd) og link mappa i journalet."""
    if _surv.get("8k_oppe"):
        return
    _surv["8k_oppe"] = True
    try:
        vol = nover_pakke()
        før = tel_PIC(vol) if vol else None
        r = osc_send("_takePicture",
                     {"origin": PIC_ORIGIN, "stiching": PIC_STITCH, "delay": 0},
                     timeout=60)
        if (r.get("state") or "") not in ("done", "inProgress"):
            logg("overvaking 8K: kamera sa nei (%s)"
                 % str(r.get("error"))[:100])
            return
        mappe = None
        t0 = time.time()
        while time.time() - t0 < 180:
            time.sleep(5)
            if vol and tel_PIC(vol) > før:
                # mappa som er komen til: tel_PIC aukar — finn navnet
                rr = indeks_henta("/mnt/media_rw/" + vol, "127.0.0.1", 1)
                mapper = sorted((x["namn"] for x in rr.get("rader", [])
                                 if x["namn"].startswith("PIC_")))
                if mapper:
                    mappe = mapper[-1]
                break
        def oppdater(j):
            for h in j:
                if h.get("id") == hendeles_id:
                    h["pic8k"] = mappe or "ja"
                    if mappe and vol:
                        h["vol"] = vol
            return j
        surv_journal_endre(oppdater)
        logg("overvaking 8K: ferdig %s" % (mappe or "(mappa vart ikkje funnen)"))
    except Exception as e:
        logg("overvaking 8K feila: %s" % str(e)[:120])
    finally:
        _surv["8k_oppe"] = False

def surv_hending(pano_jpeg, klassifikasjon):
    """Lagrar bilete + journalføre; returnerer føringsdict."""
    os.makedirs(SURV_BILDE, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    fil = "surv_%s.jpg" % ts
    try:
        with open(SURV_BILDE + "/" + fil, "wb") as f:
            f.write(pano_jpeg)
    except Exception as e:
        logg("overvaking: bilete lagrast ikkje: %s" % str(e)[:80])
        return None
    for_ = {"id": fil, "t": time.strftime("%H:%M:%S %d.%m"),
            "gruppe": (klassifikasjon or {}).get("gruppe", "ukjent"),
            "navn": (klassifikasjon or {}).get("navn"),
            "conf": (klassifikasjon or {}).get("conf"),
            "retning": (klassifikasjon or {}).get("retning")}

    def legg_til(j):
        if not any(h.get("id") == for_["id"] for h in j):
            j.append(for_)
        return j
    j = surv_journal_endre(legg_til)
    if j is None:
        return for_
    #.prune bilete som fell ut av journalet
    gamle_ids = {h["id"] for h in j}
    try:
        for f_ in os.listdir(SURV_BILDE):
            if f_ not in gamle_ids:
                os.remove(SURV_BILDE + "/" + f_)
    except Exception:
        pass
    surv_journal_lagre(j)
    return for_

def surv_loop(sens, kuleson):
    """Hovudvakta: rørsledeteksjon på preview → hending med klassifisering."""
    import queue as _queue
    import io
    import numpy as np
    from PIL import Image
    stopp = _surv["stopp"]
    _surv.update(gang=True, feil=None, rammer=0, hendingar=0,
                 start_t=time.time(), tilstand="startar preview")
    if not preview_ta():
        _surv.update(tilstand="feila", feil="preview kom ikkje i gang",
                     gang=False)
        return
    logg("overvaking starta (sens %.3f, kuleson %d s)" % (sens, kuleson))
    proc = None
    forrige = None
    treff_paa_rad = 0
    siste_hend_t = 0.0
    siste_ramme_t = time.time()
    ko = _queue.Queue(maxsize=4)

    def lesar(p):
        while True:
            chunk = p.stdout.read(4096)
            if not chunk:
                ko.put(None)
                return
            ko.put(chunk)

    try:
        # publisering på RTMP kjører i gang litt etter at _previewUrl oppstod —
        # spelar som koplar seg FØR publishing heng livlaus (bevist 27.12).
        t0 = time.time()
        while time.time() - t0 < 25 and not stopp.is_set():
            time.sleep(0.5)
        while not stopp.is_set():
            _surv["puls"] = _surv.get("puls", 0) + 1
            if proc is None:
                proc = subprocess.Popen(
                    ["ffmpeg", "-loglevel", "error", "-i", RTMP,
                     "-vf", "scale=960:-2", "-r", "2", "-q:v", "6",
                     "-f", "mpjpeg", "-boundary_tag", BOUNDARY, "pipe:1"],
                    stdout=subprocess.PIPE, bufsize=0)
                threading.Thread(target=lesar, args=(proc,), daemon=True).start()
                _surv["tilstand"] = "lyttar etter rørsle"
            try:
                chunk = ko.get(timeout=5)
            except _queue.Empty:
                if time.time() - siste_ramme_t > 40:
                    logg("overvaking: ingen ramme på 40 s — startar ffmpeg på nytt")
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    proc = None
                    forrige = None
                    siste_ramme_t = time.time()
                continue
            if chunk is None:  # pipe/slutt
                try:
                    proc.kill()
                except Exception:
                    pass
                proc = None
                if stopp.is_set():
                    break
                logg("overvaking: ffmpeg-pipe døydd — ny på 5 s")
                siste_ramme_t = time.time()
                for _ in range(5):
                    if stopp.is_set():
                        break
                    time.sleep(1)
                continue
            _surv["mottatte_bitar"] = _surv.get("mottatte_bitar", 0) + len(chunk)
            blobber, rest = _surv_tom_mixed(_surv_ramme_buffer[0] + chunk)
            _surv_ramme_buffer[0] = rest
            for blob in blobber:
                siste_ramme_t = time.time()
                _surv["rammer"] += 1
                try:
                    g = np.asarray(Image.open(io.BytesIO(blob)).convert("L")
                                   .resize((160, 80)), dtype=np.int16)
                except Exception:
                    continue
                if forrige is not None:
                    lys = float(g.mean())
                    _surv["lys"] = round(lys, 1)
                    mørkt = lys < SURV_MØRK_TERSKEL
                    if mørkt and "mørkt" not in _surv["tilstand"]:
                        _surv["tilstand"] = "mørkt (lys %.0f) — vaktpausar" % lys
                    elif not mørkt and _surv["tilstand"].startswith("mørkt"):
                        _surv["tilstand"] = "lyttar etter rørsle"
                    endring = float(np.mean(np.abs(g - forrige) > 28))
                    _surv["endring"] = round(endring, 4)
                    _surv["maks_endring"] = max(_surv.get("maks_endring") or 0,
                                                endring)
                    if endring > sens and not mørkt:
                        treff_paa_rad += 1
                    else:
                        treff_paa_rad = 0
                    no = time.time()
                    if treff_paa_rad >= 2 and (no - siste_hend_t) >= kuleson:
                        treff_paa_rad = 0
                        siste_hend_t = no
                        _surv["tilstand"] = "rørsle! tek bilete…"
                        hi = _surv_fullframe()
                        klass = None
                        try:
                            klass = surv_klassifiser(hi or blob)
                        except Exception as e:
                            logg("overvaking: klassifisering feila: %s" % str(e)[:100])
                        for_ = surv_hending(hi or blob, klass)
                        if for_ and _surv.get("foto8k"):
                            threading.Thread(target=surv_8k,
                                             args=(for_["id"],), daemon=True).start()
                        if for_:
                            _surv["hendingar"] += 1
                            logg("overvaking: %s%s (%s)" % (
                                for_["gruppe"],
                                " — " + for_["navn"] if for_["navn"] else "",
                                for_["retning"] or "?"))
                forrige = g
                # vakt: temperatur
                if _surv["rammer"] % 60 == 0:
                    t = surv_temp()
                    _surv["temp"] = t
                    if t and t > 105000:
                        _surv["feil"] = "for varm (%d.%d °C) — stoppar" % (
                            t // 1000, (t % 1000) // 100)
                        logg("overvaking stoppar pga. varme: %s" % _surv["feil"])
                        stopp.set()
                        break
        _surv["tilstand"] = "stoppa av brukar" if stopp.is_set() else "ferdig"
    except Exception as e:
        _surv.update(tilstand="feila", feil="krasj: %s" % str(e)[:150])
        logg("overvaking krash: %s" % str(e)[:150])
    finally:
        if proc is not None:
            try:
                proc.kill()
            except Exception:
                pass
        preview_slepp()
        _surv["gang"] = False
        _surv["traad"] = None

_surv_ramme_buffer = [b""]

def _surv_vol_oppdater():
    v = None
    try:
        v = nover_pakke()
    except Exception:
        pass
    _surv["vol_cache"] = [v, time.time()]
    return v

def surv_vol_status():
    c = _surv.get("vol_cache")
    if c and c[0] and c[1] > time.time() - 120:
        return c[0]
    return _surv_vol_oppdater()

def surv_api(ruv):
    h = ruv.get("handling", "status")
    if h == "status":
        kjorande = _surv["traad"] is not None
        return 200, {"gang": _surv["gang"], "tilstand": _surv["tilstand"],
                     "traad_i_live": bool(_surv["traad"] and _surv["traad"].is_alive()),
                     "puls": _surv.get("puls"), "bitar": _surv.get("mottatte_bitar"),
                     "buf": len(_surv_ramme_buffer[0]),
                     "feil": _surv["feil"], "rammer": _surv["rammer"],
                     "hendingar": _surv["hendingar"], "sens": _surv["sens"],
                     "kuleson": _surv["kuleson"], "temp": surv_temp(),
                     "lys": _surv.get("lys"),
                     "endring": _surv.get("endring"),
                     "maks_endring": _surv.get("maks_endring"),
                     "foto8k": _surv.get("foto8k", True),
                     "yolo": (False if _yolo is False else
                              os.path.exists(SURV_DIR + "/yolov8n.onnx")),
                     "vol": surv_vol_status(),
                     "hendelser": surv_journal_hent()[-60:][::-1]}
    if h == "start":
        if _surv["gang"]:
            return 409, {"error": "overvaking køyrer alt"}
        if _tl["gang"]:
            return 409, {"error": "timelapse køyrer — stopp den først"}
        if _kalib["gang"]:
            return 409, {"error": "autokalibrering køyrer — stopp den først"}
        if _manuell["open"]:
            return 409, {"error": "manuell eksponering open — trykk ☀️ Auto først"}
        if sikring_er_aktiv():
            return 503, {"error": "sikring aktiv — vent nokre minutt"}
        if not os.path.exists(SURV_DIR + "/yolov8n.onnx"):
            return 500, {"error": "modell manglar: /opt/surveillance/yolov8n.onnx"}
        try:
            _surv["sens"] = min(0.5, max(0.005, float(ruv.get("sens", _surv["sens"]))))
            _surv["kuleson"] = min(3600, max(5, int(ruv.get("kuleson", _surv["kuleson"]))))
        except Exception:
            pass
        if "foto8k" in ruv:
            _surv["foto8k"] = bool(ruv["foto8k"])
        surv_conf_lagre()
        _surv["stopp"] = threading.Event()
        _surv_ramme_buffer[0] = b""
        _surv["traad"] = threading.Thread(
            target=surv_loop, args=(_surv["sens"], _surv["kuleson"]), daemon=True)
        _surv["traad"].start()
        return 200, {"melding": "overvaking startar — preview tek ~30 s"}
    if h == "stop":
        if not _surv["gang"]:
            return 200, {"melding": "ingen overvaking køyrer"}
        _surv["stopp"].set()
        return 200, {"melding": "stoppar overvaking…"}
    if h == "tom":
        j = []
        surv_journal_lagre(j)
        try:
            for f_ in os.listdir(SURV_BILDE):
                os.remove(SURV_BILDE + "/" + f_)
        except Exception:
            pass
        logg("overvaking: galleri tømt")
        return 200, {"melding": "galleri tømt"}
    return 400, {"error": "ukjend handling"}

# ------------------------- filbrowser via :8000 -------------------------------
import re as _re

def indeks_henta(sti, vert, nivel):
    """Mongoose-indeksen på port 8000 er einaste vegen ut til SD-innhaldet —
    chroota ser ikkje /mnt/media_rw. Nivå 0 = volum, 1 = PIC/VID-mapper, 2 = filer."""
    try:
        html = urllib.request.urlopen("http://127.0.0.1:8000" + sti + "/",
                                      timeout=10).read().decode("utf-8", "replace")
    except Exception as e:
        return {"error": "kameraets filtenar svartar ikkje: %s" % e}
    rader = []
    for tr in _re.findall(r"<tr>(.*?)</tr>", html, _re.S):
        m = _re.search(r'href="([^"]+?)(/)?"[^>]*>([^<]+)', tr)
        if not m:
            continue
        namn, er_mappe = m.group(3).strip().rstrip("/"), bool(m.group(2))
        if namn in ("", "..", "Name", "name"):
            continue
        celler = [c.strip() for c in _re.findall(r"<td[^>]*>(?:<a[^>]*>)?([^<]*)", tr)]
        storrelse = dato = ""
        for c in celler[1:]:
            if c.isdigit():
                storrelse = c
            elif "/" in c or "-" in c:
                dato = c
        if nivel == 0 and not (er_mappe and _re.match(r"^[0-9A-F]{4}-[0-9A-F]{4}$", namn)):
            continue
        if nivel == 1 and not (er_mappe and _re.match(r"(PIC|VID|LIVE|AUD)_", namn)):
            continue
        if nivel == 2 and (er_mappe or not namn.lower().endswith(
                (".jpg", ".mp4", ".dat", ".prj", ".png", ".json", ".xml",
                 ".dng"))):
            continue
        rader.append({"namn": namn, "mappe": er_mappe,
                      "storrelse": int(storrelse) if storrelse.isdigit() else None,
                      "dato": dato,
                      "url": "http://%s:8000%s/%s%s" % (vert, sti, namn, "/" if er_mappe else "")})
    return {"rader": sorted(rader, key=lambda r: r["namn"], reverse=True)}


# ----------------------------- timelapse-planleggjar --------------------------
_tl = {"traad": None, "stopp": None, "gang": False, "mode": None,
       "skutt": 0, "total": 0, "start_t": 0, "slutt_t": 0,
       "tilstand": "iddande", "feil": None, "intervall": 0}

def tel_PIC(vol):
    r = indeks_henta("/mnt/media_rw/" + vol, "127.0.0.1", 1)
    return sum(1 for x in r.get("rader", []) if x["namn"].startswith("PIC_"))

def nover_pakke():
    """Finn noverande lagringsvolum frå catch-all: /mnt/media_rw under 8000."""
    r = indeks_henta("/mnt/media_rw", "127.0.0.1", 0)
    return (r["rader"][0]["namn"] if r.get("rader") else None)

def timelapse_loop(mode, intervall, varighet_min, ekspo, vol):
    slutt = time.time() + varighet_min * 60
    _tl.update(slutt_t=slutt, start_t=time.time(), feil=None, skutt=0)
    _tl["total"] = max(1, int(varighet_min * 60 / max(intervall, 20))) if mode == "bilete" else 0
    try:
        if ekspo and mode == "bilete":
            kode, svar = manuell_opne(iso=ekspo["iso"], lang=ekspo["lang"])
            if kode != 200:
                _tl["feil"] = "eksponering: %s" % json.dumps(svar, ensure_ascii=False)[:150]
                _tl["tilstand"] = "feila"
                return
        if mode == "video":
            utfor("rec_start")
            _tl["tilstand"] = "tek video"
            while time.time() < slutt and not _tl["stopp"].is_set():
                time.sleep(5)
            utfor("rec_stop")
        else:
            tel0 = tel_PIC(vol)
            while time.time() < slutt and not _tl["stopp"].is_set():
                _tl["tilstand"] = "tek bilete %d" % (_tl["skutt"] + 1)
                r = osc_send("_takePicture", piksel_payload(), timeout=60)
                if (r.get("state") or "") in ("done", "inProgress"):
                    # vent til fila eigentleg landar — serielt, elles stablear modulen
                    t0 = time.time()
                    while time.time() - t0 < 150 and not _tl["stopp"].is_set():
                        time.sleep(7)
                        if tel_PIC(vol) > tel0 + _tl["skutt"]:
                            _tl["skutt"] += 1
                            break
                    else:
                        _tl["feil"] = "bilete %d landa ikkje på kortet" % (_tl["skutt"] + 1)
                else:
                    _tl["feil"] = str((r.get("error") or {}).get("code")) + " " + str((r.get("error") or {}).get("description") or "")[:60]
                if _tl["stopp"].is_set():
                    break
                _tl["tilstand"] = "ventar på neste lukar"
                sovd = 0
                while sovd < intervall and not _tl["stopp"].is_set() and time.time() < slutt:
                    time.sleep(2)
                    sovd += 2
        _tl["tilstand"] = "stoppa av brukar" if _tl["stopp"].is_set() else "ferdig"
        logg("Timelapse %s: %d bilete, feil: %s" % (mode, _tl["skutt"], _tl["feil"] or "ingen"))
    except Exception as e:
        _tl["feil"] = "krasj: %s" % e
        _tl["tilstand"] = "feila"
    finally:
        if ekspo and mode == "bilete":
            try:
                manuell_lukk()
            except Exception:
                pass
        _tl["gang"] = False


def timelapse_api(handling, ruv):
    if handling == "status":
        att = max(0, int(_tl["slutt_t"] - time.time())) if _tl["gang"] else 0
        return 200, {k: _tl[k] for k in
                     ("gang", "mode", "skutt", "total", "tilstand", "feil", "intervall")} | {"att_s": att}
    if handling == "stopp":
        if not _tl["gang"]:
            return 200, {"melding": "ingen timelapse køyrer"}
        _tl["stopp"].set()
        return 200, {"melding": "stoppar etter pågåande bilete"}
    # start
    if _tl["gang"]:
        return 409, {"error": "timelapse køyrer allereie"}
    if _live["proc"] is not None or _lens["proc"] is not None or _preview["ref"] > 0:
        return 409, {"error": "LIVE/preview er open — stopp han først (timelapse krev kviletilstand)"}
    mode = ruv.get("mode", "bilete")
    try:
        intervall = max(20, int(ruv.get("intervall", 60)))
        varighet = min(600, max(1, int(ruv.get("varighet", 30))))
        lang = int(ruv.get("lang", 0))      # langeksposisjon i sekund, 0 = auto
        iso = min(19, max(1, int(ruv.get("iso", 10))))
    except (TypeError, ValueError):
        return 400, {"error": "intervall/varighet/lang/iso må vere tal"}
    ekspo = {"iso": iso, "lang": lang} if (lang > 0 and mode == "bilete") else None
    if lang > 0 and mode == "bilete":
        intervall = max(intervall, lang + 15)   # eksponering + skriving i pennen
    if _manuell["open"]:
        manuell_lukk()                          # deterministisk utgangspunkt
        time.sleep(7)
    vol = nover_pakke()
    if not vol:
        return 503, {"error": "fann inget minnekort"}
    try:
        fri = indeks_henta("/mnt/media_rw/" + vol, "127.0.0.1", 1)
        if not fri.get("rader") and "error" in fri:
            return 503, {"error": fri["error"]}
    except Exception:
        pass
    ev_est = int(varighet * 60 / intervall) if mode == "bilete" else 0
    per_bilete_mb = 25   # 6x origin + pano ~ dette slaget
    om_mb = ev_est * per_bilete_mb if mode == "bilete" else int(varighet * 20)
    _tl["stopp"] = threading.Event()
    _tl.update(gang=True, mode=mode, intervall=intervall, skutt=0,
               feil=None, tilstand="startar")
    _tl["traad"] = threading.Thread(target=timelapse_loop,
                                    args=(mode, intervall, varighet, ekspo, vol),
                                    daemon=True)
    _tl["traad"].start()
    logg("Timelapse starta: %s %d s × %d min%s" % (
        mode, intervall, varighet,
        (" (manuell %s s ISO-trinn %s)" % (lang, iso)) if ekspo else ""))
    return 200, {"melding": "timelapse køyrer (~%d bilete, ~%d MB)" % (ev_est, om_mb),
                 "varighet_min": varighet, "intervall": intervall}


def kall_preset(namn):
    """Preset-bar (auto-EV). SANNA FAGA 23.12.26 (avlesning + bilete med
    kvitt/sølt innhald som bevis): shutter_value/iso_value/long_shutter
    VERKAR — men krev EKSPO_PREVIEW-payloaden (map:flat + audio). Med
    3840x1920-panopreview svarar modulen «change failed» (-462), og i idle
    kjem -413. Den veggen handterer manuell_opne()/manuell_lukk(); dette er
    berre auto-modus med EV-bias (aaa_mode=1 + ev_bias)."""
    PRESET = {
        "auto":    [("aaa_mode", 1), ("ev_bias", 0)],
        "svakt":   [("aaa_mode", 1), ("ev_bias", 100)],
        "astro":   [("aaa_mode", 1), ("ev_bias", 200)],
    }
    if namn not in PRESET:
        return 400, {"error": "ukjend preset"}
    if _manuell["open"]:
        manuell_lukk()      # auto-preset = manuell tilstand skal vekk
        if namn == "auto":
            return 200, {"melding": "manuell eksponering lukka — auto", "steg": []}
        time.sleep(7)
    if not preview_ta():
        return 502, {"error": "preview kom ikkje i gang (tilståndslåst? prøv Kraft-nullstilling)"}
    steg = []
    try:
        for p, v in PRESET[namn]:
            r = osc_send("_setOptions", {"property": p, "value": v}, timeout=25)
            kst = r.get("state") or str((r.get("error") or {}).get("code"))
            steg.append("%s=%s: %s" % (p, v, kst))
            if kst != "done":
                return 502, {"error": "preset feila", "steg": steg}
    finally:
        preview_slepp()
    logg("Preset %s: %s" % (namn, " | ".join(steg)))
    meirk = "" if namn == "auto" else " (auto-ISO lyfter linsa — ingen ekte lukarstyring på 2.5.4)"
    return 200, {"steg": steg, "melding": "Preset %s sett%s" % (namn, meirk)}


# --------------------------------- handlinger ---------------------------------
# ------------------------- Mediaadministrasjon (via OSC-shell) ----------------
# Ingen delete/format-kommando finst i Pro-API-et (dok + kameralogg sela 23.12)
# — einaste vegen er camera._startShell (rot, Android-navet) som òg stod for
# omstarten 23.12. Dørfare unngått ved: server-side regex, gyldig namn MUST
# eksistere i live-indeksen, og VERIFIKASJON ved tilbakeslesing etterpå.
MAPPEREG = _re.compile(r"^(?:PIC|VID)_[0-9_]{10,}$")


def kart_info():
    """(volumnamn, [mappe...] fra live-indeks :8000 — autoritativ fasit)."""
    r = indeks_henta("/mnt/media_rw", "127.0.0.1", 0)
    vols = [x["namn"] for x in r.get("rader", []) if x.get("mappe")]
    if not vols:
        return None, []
    r1 = indeks_henta("/mnt/media_rw/" + vols[0], "127.0.0.1", 1)
    return vols[0], [x["namn"] for x in r1.get("rader", []) if x.get("mappe")]


def les_kamerFil(uri_sti):
    return urllib.request.urlopen("http://127.0.0.1:8000" + uri_sti,
                                  timeout=10).read().decode("utf-8", "replace")


def media_api(ruv):
    h = ruv.get("handling", "")
    # Berre aktivitet som SKRIVfiler akkurat no, eller som slettar heile kortet,
    # skal sperra. Manuell økt/live/linsevisning held kameraet våkent, men skriv
    # ikkje PIC/VID-mapper av seg sjølve — tidlegare blokkerte dei slett for alltid.
    skrivande = {"timelapse-serie": _tl.get("gang"), "videoopptak": _rec["on"],
                 "kalibrering": _kalib["gang"], "bilete underveis": _lens["proc"]}
    alt = dict(skrivande)
    alt["manuell eksponering"] = _manuell["open"]
    alt["live"] = _live["proc"]
    vsperre = skrivande if h in ("slett", "tøm") else (alt if h == "format" else {})
    blocking = [n for n, a in vsperre.items() if a]
    if blocking:
        return 409, {"error": "mediaforvalting er stengt medan " + " + ".join(blocking) +
                              " køyrer — vent til det er ferdig"}
    vol, mapper = kart_info()
    if not vol:
        return 502, {"error": "SD-kort finst ikkje (tatt ut?)"}
    if h == "probe":  # read-only: kva seier Androids volumverktøy
        osc_send("_startShell", {"cmd": "sm list-volumes all > "
                 "/data/local/tmp/vols.txt 2>&1"}, timeout=25)
        time.sleep(3)
        try:
            return 200, {"utskrift": les_kamerFil("/data/local/tmp/vols.txt")[:700],
                         "volum": vol}
        except Exception as e:
            return 502, {"error": "probe-fil kom ikkje: %s" % str(e)[:80]}
    if h == "slett":
        m = str(ruv.get("mappe", ""))
        if not MAPPEREG.match(m) or m not in mapper:
            return 400, {"error": "ukjend fangst — berre PIC_/VID_-mapper i valgt volum"}
        osc_send("_startShell", {"cmd": "sync; rm -rf '/mnt/media_rw/%s/%s'"
                 % (vol, m)}, timeout=30)
        logg("Media: slettar %s/%s" % (vol, m))
        for _ in range(15):
            time.sleep(3)
            if m not in kart_info()[1]:
                return 200, {"melding": "%s er sletta (verifisert)" % m}
        return 502, {"error": "sletning ikkje bekrefta ennå — sjå loggen"}
    if h == "tøm":
        if ruv.get("bekreft") is not True:
            return 400, {"error": "må bekreftast"}
        slette = [m for m in mapper if MAPPEREG.match(m)][:400]
        if not slette:
            return 200, {"melding": "allereie tom"}
        osc_send("_startShell", {"cmd": "sync; rm -rf " + " ".join(
            "'/mnt/media_rw/%s/%s'" % (vol, m) for m in slette)}, timeout=40)
        logg("Media: tømmer %d fangstar på %s" % (len(slette), vol))
        for _ in range(20):
            time.sleep(3)
            gjenv = [m for m in kart_info()[1] if MAPPEREG.match(m)]
            if not gjenv:
                return 200, {"melding": "%d fangstar sletta (verifisert tom)"
                             % len(slette)}
        return 502, {"error": "%d mapper gjenstår — delvis sletning" % len(gjenv)}
    if h == "format":
        if ruv.get("bekreft") != "FORMAT":
            return 400, {"error": 'skriv det store ordet FORMAT for å stadfeste'}
        osc_send("_startShell", {"cmd": "sm list-volumes all > "
                 "/data/local/tmp/vols.txt 2>&1"}, timeout=25)
        time.sleep(3)
        try:
            txt = les_kamerFil("/data/local/tmp/vols.txt")
        except Exception:
            return 502, {"error": "volume-liste kom ikkje — formaterer ikkje blindt"}
        disk = None
        for ln in txt.splitlines():
            if vol in ln:
                d = _re.search(r"(\d+,\d+)\b", ln)
                if d and "private" not in ln:
                    disk = d.group(1)
                break
        if not disk:
            return 502, {"error": "disk-ID for %s ikkje funna (eller privat "
                                  "adoptert) — formaterer ikkje blindt. Rutene: %s"
                                  % (vol, txt[:250])}
        osc_send("_startShell", {"cmd": "vdc volume format %s" % disk}, timeout=40)
        logg("Media: FORMATERER kort (%s, Android-disk %s)" % (vol, disk))
        for _ in range(25):
            time.sleep(4)
            v2, m2 = kart_info()
            if v2 and not [m for m in m2 if MAPPEREG.match(m)]:
                return 200, {"melding": "format ferdig — kortet er tomt og montert "
                                        "att (%s)" % v2}
        return 502, {"error": "format ikkje bekrefta på 100 s — kontroller Filer"}
    return 400, {"error": "handling manglar"}


# ------------------------- Autokalibrering (bracket → beste innstilling) --------
# Lagra kalibreringsoppsett: overlev_restart, eitt oppsett per scenario.
KAL_FIL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kalib.json")

def kal_laste():
    try:
        with open(KAL_FIL) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}

def kal_lagre(scenario, iso_idx, lang, wb_idx, wbnavn, luminans, short=0):
    d = kal_laste()
    d[scenario] = {"navn": KAL_NAVN.get(scenario, scenario.capitalize()),
                   "scenario": scenario, "iso_idx": iso_idx,
                   "iso": "AUTO" if iso_idx == -1 else ISO_TABELL.get(iso_idx, str(iso_idx)),
                   "lang": lang, "short": short,
                   "eks": "AUTO" if iso_idx == -1 else eks_navn(lang, short),
                   "wb_idx": wb_idx, "wb": wbnavn,
                   "luminans": luminans,
                   "dato": time.strftime("%d.%m %H:%M")}
    try:
        with open(KAL_FIL, "w") as f:
            json.dump(d, f, ensure_ascii=False)
    except Exception as e:
        logg("KAL: kunne ikkje lagre: %s" % str(e)[:80])
    return d

_kalib = {"gang": False, "logg": [], "resultat": None, "stopp": None,
          "framsteg": ""}

ISO_TABELL = {1: "100", 2: "125", 3: "160", 4: "200", 5: "250", 6: "320",
              7: "400", 8: "500", 9: "640", 10: "800", 11: "1000", 12: "1250",
              13: "1600", 14: "2000", 15: "2500", 16: "3200", 17: "4000",
              18: "5000", 19: "6400"}  # offisiell get_image_param-tabell (23.12)
WB_TABELL = {0: "auto", 1: "2700K", 6: "3200K", 2: "4000K", 3: "5000K",
             4: "6500K", 5: "7500K"}


def kal(t):
    _kalib["logg"].append(time.strftime("%H:%M:%S ") + t)
    del _kalib["logg"][:-25]
    logg("Kalibrering: " + t)


def _grafikk(fil, pixfmt):
    import subprocess
    data = urllib.request.urlopen("http://127.0.0.1:8000" + fil, timeout=45).read()
    p = "/tmp/kalib_bilete.tmp"
    open(p, "wb").write(data)
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", p, "-f", "rawvideo",
                        "-pix_fmt", pixfmt, "-"], capture_output=True, timeout=90)
    if len(r.stdout) < 1000:
        raise RuntimeError("avkoding: " + r.stderr.decode()[:80])
    return r.stdout


def luminans(fil):
    b = _grafikk(fil, "gray")
    s = sorted(b)
    return (sum(b) / len(b), s[int(len(b) * 0.95)],
            100.0 * sum(1 for x in b if x >= 253) / len(b))


def fargecast(fil):
    b = _grafikk(fil, "rgb24")
    n = len(b) // 3
    return sum(b[0::3]) / n - sum(b[2::3]) / n


import math

# Lukkar-indeks → sekund (for tidsvurdering i scoring)
SHUT_SECONDS = {1: 2.0, 4: 1.0, 7: 0.5, 9: 1/3, 10: 0.25, 11: 0.2, 13: 0.125,
                14: 0.1, 16: 1/15, 17: 0.05, 18: 0.04, 19: 1/30, 20: 0.025,
                21: 0.02, 22: 1/60, 23: 1/80, 24: 0.01, 25: 1/120, 26: 1/160,
                27: 0.005, 28: 1/240, 29: 1/320, 30: 0.0025, 31: 1/500,
                32: 1/640, 33: 1/800, 34: 0.001, 35: 1/1250, 36: 1/1600,
                37: 0.0005, 38: 1/2500, 39: 1/3200, 40: 1/4000, 41: 1/5000,
                42: 1/6400, 43: 1/8000}
KAL_NAVN = {"morgen": "Morgen", "dagslys": "Dagslys", "hurtig": "Hurtig",
            "skumring": "Skumring", "rom": "Rom", "natt": "Mørke (lang eks.)"}
# Kandidatar: (iso_idx, lang_s). Berre lang_shutter + iso verkar på stills i
# fw 2.5.4 — shutter_value blir akseptert men ignorert (målt 23.12: pixel-
# identiske bilete med 1/100 og 1/1600). AUTO eksponerer correct i lys og er
# difor fastsetting i dagslys/morgen/hurtig; stigene er berre for mørket.
KALIB_LADDER = {
    "dagslys": [], "hurtig": [], "morgen": [],
    "skumring": [(10, 2), (13, 4), (16, 8)],
    "rom":     [(6, 1), (10, 1), (13, 2), (16, 4)],
    "natt":    [(10, 6), (13, 10), (16, 15), (19, 20), (16, 8), (13, 25)],
}
# AUTO-probe: er eksponeringa innefor dette, er manuell calibration meiningslaus
AUTO_OK = (45.0, 175.0, 8.0)  # luminans låg, luminans høg, maks klipp %


def eks_navn(lang, short):
    if lang and lang > 0:
        return "%d s" % lang
    return dict(SHUT_TAB).get(short, "?")


def vent_kamera_kvile(maks=150):
    """Ventar til modulet er ferdig å sy saman førre bilete (PIC-sytting).
    Utan denne kjem 'error state pic_stiching' + SIKRING-pause (23.12)."""
    t0 = time.time()
    ro = 0
    while time.time() - t0 < maks:
        try:
            cs = (state() or {}).get("cam_state", "?")
        except Exception:
            cs = "?"
        # «maske N» = ukjend aktivitet (sytting kjem ofte der) — reknast som
        # oppteken; krev TO påfølgjande rolege avlesingar (23.12: single-shot
        # «hviler» mellom syfase lurar skriving som får -413/error)
        ro = ro + 1 if cs in ("hviler", "forhåndsvisning") else 0
        if ro >= 2:
            return True
        time.sleep(7)
    return False


def auto_ok(sn, kl):
    return AUTO_OK[0] <= sn <= AUTO_OK[1] and kl <= AUTO_OK[2]


def nytt_bilete(vol, gamle):
    for forsol in range(5):
        vent_kamera_kvile()
        r = osc_send("_takePicture", piksel_payload(), timeout=60)
        if (r.get("state") or "") in ("done", "inProgress"):
            break
        feil = str(r.get("error") or (r.get("error") or {}).get("code") or "")
        if "stiching" in feil or "error state" in feil:
            kal("modul oppteken (%s) — ventar 25 s, forsøk %d/5"
                % (feil[:44], forsol + 1))
            time.sleep(25)
            continue
        raise RuntimeError("takePicture %s" % feil[:80])
    else:
        raise RuntimeError("takePicture avvist 5 gonger — kameraet er vedvarande oppteke")
    t0 = time.time()
    m = None
    while time.time() - t0 < 180:
        time.sleep(7)
        if m is None:
            nye = [x for x in kart_info()[1]
                   if x.startswith("PIC_") and x not in gamle]
            if nye:
                m = sorted(nye)[-1]
        if m:
            base = "/mnt/media_rw/%s/%s/" % (vol, m)
            for fil in ("thumbnail.jpg", "origin_0.jpg"):
                try:
                    sn, p95, kl = luminans(base + fil)
                    return sn, p95, kl, m
                except Exception:
                    continue
    raise RuntimeError("målefil landa ikkje innan 180 s")


def kalib_loop(scenario):
    try:
        if not vent_kamera_kvile():
            kal("modul framleis oppteken etter 150 s — prøver likevel")
        vol, mapper = kart_info()
        if _manuell["open"]:
            manuell_lukk()  # probe skal gå i AUTO
            time.sleep(3)
        sn_a = kl_a = None
        if scenario != "natt":
            _kalib["framsteg"] = "mål lys i AUTO (testsakte)…"
            try:
                sn_a, _p95, kl_a, _m = nytt_bilete(vol, set(mapper))
                mapper = kart_info()[1]
                kal("AUTO-probe → luminans %.1f (klipp %.1f%%)" % (sn_a, kl_a))
            except Exception as e:
                kal("AUTO-probe slo feil (%s)" % str(e)[:80])
            if scenario == "auto":
                if sn_a is not None and auto_ok(sn_a, kl_a or 0):
                    scenario = "dagslys"
                else:
                    scenario = "natt"
                kal("auto klassifiserer miljøet som: %s" % scenario)
        kand = KALIB_LADDER[scenario]
        if sn_a is not None and auto_ok(sn_a, kl_a or 0) and not kand:
            # AUTO eksponerer korrekt — ingen manuell innstilling slår det
            # (firmaturen set lynraskaste lukker sjølv; WB skrivbar berre i
            # manuell modus og gir kvitbalanse-auto uansett best i dagslys)
            kal_lagre(scenario, -1, 0, 0, "auto", round(sn_a, 1), short=-1)
            _kalib["resultat"] = {"iso": "AUTO", "lang": 0, "short": -1,
                                  "eks": "AUTO", "wb": "auto",
                                  "luminans": round(sn_a, 1),
                                  "scenario": scenario,
                                  "avlest": {"aaa_mode": 1}}
            kal("FERDIG: AUTO eksponerer korrekt (luminans %.0f) — "
                "raskaste lukkar kameraet makteleg. Ikkje byt til manuell."
                % sn_a)
            return
        if sn_a is not None and not kand:
            kal("AUTO for mørk (%.1f) for %s — brukar rom-stigen"
                % (sn_a, scenario))
            kand = KALIB_LADDER["rom"]
        beste = None
        tabbar = 0
        for n, (iso, lang) in enumerate(kand, 1):
            if _kalib["stopp"].is_set():
                break
            eks = "%d s" % lang
            _kalib["framsteg"] = "eksponering %d/%d (ISO %s, %s)" % (
                n, len(kand), ISO_TABELL[iso], eks)
            vent_kamera_kvile(240)
            kode, svar = manuell_opne(iso=iso, lang=lang)
            if kode != 200:
                # modulet sy enno etter førre skot — uansett kva tilstanden
                # seier: fast 90 s pause og éin ny prøving (23.12 natt-løp)
                kal("ISO %s/%s avvist — ventar 90 s og prøver ein gong til"
                    % (ISO_TABELL[iso], eks))
                time.sleep(90)
                kode, svar = manuell_opne(iso=iso, lang=lang)
            if kode != 200:
                kal("avvist ISO %s/%s: %s" % (ISO_TABELL[iso], eks,
                                              str(svar)[:90]))
                continue
            time.sleep(3)
            try:
                sn, p95, kl, m = nytt_bilete(vol, set(mapper))
            except Exception as e:
                tabbar += 1
                kal("skudd ISO %s/%s: %s" % (ISO_TABELL[iso], eks, str(e)[:90]))
                if tabbar >= 3:
                    raise RuntimeError("3 skot i rad feila — kamera oppteke?")
                time.sleep(40)
                continue
            tabbar = 0
            mapper = kart_info()[1]
            if scenario == "natt":
                v = -2000.0 if kl > 2 else (sn - max(0, 12 - lang) * 4
                                            - max(0, iso - 16) * 8)
            else:
                v = -abs(sn - 120) / 6.0 - kl * 40 - iso * 1.2 - lang * 2.0
            kal("ISO %s + %s → luminans %.1f (p95 %.0f, klipp %.1f%%) score %.1f"
                % (ISO_TABELL[iso], eks, sn, p95, kl, v))
            if beste is None or v > beste[0]:
                beste = (v, iso, lang, sn)
        if beste is None:
            _kalib["resultat"] = {"error": "ingen av prøvene lykkast"}
            return
        _, iso, lang, sn = beste
        vent_kamera_kvile(240)
        wbs = [0, 4] if scenario == "natt" else [0, 6, 4]
        beste_wb, vwb = 0, None
        for wb in wbs:
            if _kalib["stopp"].is_set():
                break
            _kalib["framsteg"] = "kvitbalanse %s" % WB_TABELL[wb]
            r = osc_send("_setOptions", {"property": "wb", "value": wb},
                         timeout=25)
            if (r.get("state") or "") != "done":
                kal("WB %s avvist" % WB_TABELL[wb])
                continue
            time.sleep(2)
            try:
                sn2, _, _, m2 = nytt_bilete(vol, set(kart_info()[1]))
                cast = fargecast("/mnt/media_rw/%s/%s/thumbnail.jpg" % (vol, m2))
            except Exception as e:
                kal("wb-skudd: %s" % str(e)[:80])
                continue
            mapper = kart_info()[1]
            v = (sn2 if scenario == "natt" else 0.0) - abs(cast) * (
                1.5 if scenario == "natt" else 3.5)
            kal("WB %s → R-B avvik %+.1f (luminans %.1f)"
                % (WB_TABELL[wb], cast, sn2))
            if vwb is None or v > vwb:
                vwb, beste_wb = v, wb
        kode, _ = manuell_opne(iso=iso, lang=lang)
        osc_send("_setOptions", {"property": "wb", "value": beste_wb},
                 timeout=25)
        time.sleep(1)
        r = osc_send("_getImageParam", None, timeout=20)
        cache_bildeparam(r)
        if kode == 200:
            _manuell.update(iso=iso, lang=lang)
        kal_lagre(scenario, iso, lang, beste_wb, WB_TABELL[beste_wb],
                  round(sn, 1))
        _kalib["resultat"] = {"iso": ISO_TABELL[iso], "lang": lang,
                              "short": -1, "eks": "%d s" % lang,
                              "wb": WB_TABELL[beste_wb], "luminans": round(sn, 1),
                              "scenario": scenario,
                              "avlest": {k: (r.get("results") or {}).get(k) for k in
                                         ("iso_value", "long_shutter", "wb",
                                          "aaa_mode")}}
        kal("FERDIG: ISO %s, %d s, WB %s aktiv no — ☀️ Auto når du er ferdig%s"
            % (ISO_TABELL[iso], lang, WB_TABELL[beste_wb],
               "" if kode == 200 else " (MERK: oppretting avvist!)"))
    except Exception as e:
        _kalib["resultat"] = {"error": "krasj: %s" % str(e)[:150]}
    finally:
        _kalib["gang"] = False
        _kalib["framsteg"] = ""


_kort = {"ts": 0.0, "txt": None, "fri_gb": None, "brukt_pct": None}
def kort_info():
    """df over SD-volumet, via _startShell (same mønster som probe). Cache 45 s."""
    if _kort["txt"] is not None and time.time() - _kort["ts"] < 45:
        return _kort
    vol = kart_info()[0]
    if not vol:
        _kort.update(txt=None, fri_gb=None, brukt_pct=None, ts=time.time())
        return _kort
    osc_send("_startShell", {"cmd": "df /mnt/media_rw/%s > "
             "/data/local/tmp/df.txt 2>&1" % vol}, timeout=25)
    for _ in range(8):
        time.sleep(2)
        try:
            txt = les_kamerFil("/data/local/tmp/df.txt")
            if txt.strip():
                break
        except Exception:
            txt = ""
    else:
        txt = ""
    _kort["txt"] = txt[:400]
    _kort["fri_gb"] = _kort["brukt_pct"] = None
    def _kb(t):  # Android-toybox: "59.5G" / "73.9M" / "131072" (block)
        t = t.strip().upper()
        mult = {"K": 1.0, "M": 1024.0, "G": 1024.0**2, "T": 1024.0**3}
        for suf, m in mult.items():
            if t.endswith(suf):
                return float(t[:-1]) * m
        return float(t)
    for ln in txt.splitlines():
        f = ln.split()
        if vol in ln and len(f) >= 4:
            try:
                # toybox-df rekkje opp without %-kolonne — rekn sjølv
                i = [j for j, x in enumerate(f) if vol in x][0]
                brukt, fri = _kb(f[i + 2]), _kb(f[i + 3])
                _kort["fri_gb"] = round(fri / 1024.0 / 1024.0, 1)
                tot = brukt + fri
                _kort["brukt_pct"] = int(round(100.0 * brukt / tot)) if tot > 0 else 0
            except (ValueError, IndexError):
                pass
            break
    _kort["ts"] = time.time()
    return _kort


def kalibrer_api(ruv):
    h = ruv.get("handling", "status")
    if h == "status":
        return 200, dict((k, v) for k, v in _kalib.items() if k != "stopp")
    if h == "stop":
        if _kalib["stopp"]:
            _kalib["stopp"].set()
        return 200, {"melding": "stoppar etter noverande skot"}
    if h == "start":
        if _kalib["gang"]:
            return 409, {"error": "kalibrering køyrer allereie"}
        if _tl["gang"] or _live["proc"] or _lens["proc"] or _rec["on"]:
            return 409, {"error": "andre opptak går — stopp først"}
        scen = ruv.get("scenario", "auto")
        if scen not in ("auto",) + tuple(KALIB_LADDER):
            return 400, {"error": "scenario: auto/" + "/".join(KALIB_LADDER)}
        _kalib.update(gang=True, logg=[], resultat=None,
                      stopp=threading.Event(), framsteg="startar")
        threading.Thread(target=kalib_loop, args=(scen,), daemon=True).start()
        return 200, {"melding": "kalibrering starta (%s) — ca 4–7 min" % scen}
    return 400, {"error": "handling manglar"}


# ---------- 📦 Sy-boks: kameraet sin eigen stitch-engine (Tegra) ----------
# Protokolen er rekna ut av kameraet sine eigne historiske loggar
# (camerad/FIFO, /osc/commands/stitch — eigen portal utan OSC-sesjon).
# "stitch mode not enable" er NORMAL tilstand når boksen er AV — disse
# feila må difor ALDRIG telast på sikringa (berre osc_send gjer det).

def osc_stitch(name, params=None, timeout=20):
    body = {"name": name}
    if params is not None:
        body["parameters"] = params
    req = urllib.request.Request(OSC + "/osc/commands/stitch",
                                 data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        return json.loads(urllib.request.urlopen(req, timeout=timeout).read().decode())
    except Exception as e:
        return {"state": "error", "error": {"description": str(e)[:160]}}


def box_task(vol, m):
    """Ein syteoppgå — format bevist live 2026-12-30 (code:0, finish ~40 s).
    GIR equirectangulær 7680x3840 RAW-DNG. gyro=False = ingen horisontlåsning
    (referansen frå Hugin-pipen er utan gyro korreksjon)."""
    return {
        "input": {"path": "/mnt/media_rw/%s/%s" % (vol, m)},
        "uuid": str(uuid.uuid4()).upper(),
        "output": {"fileSizeKB": 0,
                   "image": {"width": 7680, "height": 3840},
                   "file": "/mnt/media_rw/%s/stitch/%s_cam.dng" % (vol, m)},
        "state": "pending",
        "gyro": {"enable": False},
        "blend": {"mode": "normal", "calibration": {"captureTime": 0}},
    }


def box_status():
    r = osc_stitch("stitcher.query_task_list")
    if r.get("state") != "done":
        d = ((r.get("error") or {}).get("description") or "")
        if "-413" in json.dumps(r) or "not enable" in d or "stich" in d.lower() or "stitch" in d.lower():
            return {"modus": "av"}
        return {"modus": "ustad", "feil": d[:160]}
    t = {"ventar": 0, "underveis": 0, "ferdig": 0, "feila": 0}
    egne = []
    for x in r.get("results", {}).get("list", []):
        p = x.get("parameters", {})
        ut = p.get("output", {}).get("file") or ""
        if not ut.endswith("_cam.dng"):
            continue          # gammalt oppsett frå tidlegare eigar — ignorer
        st = (x.get("state") or "").lower()
        if st == "finish":
            t["ferdig"] += 1
        elif st == "error":
            t["feila"] += 1
        elif st in ("running", "stitching", "processing"):
            t["underveis"] += 1
        else:
            t["ventar"] += 1
        egne.append({"m": (p.get("input", {}).get("path") or "").rsplit("/", 1)[-1],
                     "state": st})
    egne.sort(key=lambda z: z["m"])
    return {"modus": "på", "teljar": t, "sy_no": t["underveis"] > 0,
            "vol": nover_pakke(),
            "siste": egne[-6:]}


def box_stitch_start():
    vol = nover_pakke()
    if not vol:
        return 502, {"error": "fann ikkje SD-kort"}
    st = box_status()
    if st.get("modus") != "på":
        return 409, {"error": "Sy-boksen er AV — slå på med knappen på "
                              "kameraet til «ventar på syoppgåver»"}
    r1 = indeks_henta("/mnt/media_rw/" + vol, "127.0.0.1", 1)
    pics = [x["namn"] for x in r1.get("rader", [])
            if x["namn"].startswith("PIC_")]
    rs = indeks_henta("/mnt/media_rw/%s/stitch" % vol, "127.0.0.1", 2)
    sydd = set(x["namn"][:-8] for x in rs.get("rader", [])
               if x["namn"].endswith("_cam.dng"))
    nye = [m for m in pics if m not in sydd]
    if not nye:
        return 200, {"melding": "ingen nye å sy — alle PIC_-mapper finst "
                                "allereie i stitch/"}
    taskar = [box_task(vol, m) for m in nye]
    for i in range(0, len(taskar), 40):
        r = osc_stitch("stitcher.add_task", taskar[i:i + 40], timeout=40)
        if r.get("state") != "done":
            return 502, {"error": "add_task avvist: %s"
                                 % json.dumps(r, ensure_ascii=False)[:200]}
    r2 = osc_stitch("stitcher.start_task_list")
    logg("Sy-boks: la til %d taskar (allereie sydd: %d)" % (len(taskar), len(sydd)))
    return 200, {"melding": "%d mapper i kø — camera syr (~40 s per bilete), "
                            "resultat i stitch/ på kortet" % len(taskar),
                 "start": r2.get("state")}


# ---------- i18n: 🇳🇴 → 🇬🇧 (valfritt språk, styrast frå headeren) ----------
SPRAAK = {"val": "nn"}

TX_PHRASES = [
    ("Sy-maskina er stoppa. Viser skjermen på kameraet framleis symodus, trykk den fysiske knappen éin gong for nullstilling.",
     "The stitching engine is stopped. If the camera screen still shows stitch mode, press the physical button once to reset it."),
    ("Sy-boksen er allereie AV", "The stitch box is already OFF"),
    ("Sy-modus er PÅ — sletting krev at du slår han AV først (⏏)",
     "Stitch mode is ON — you must turn it OFF first (⏏)"),
    ("stitch/ er tom frå før", "stitch/ is already empty"),
    (" sydde filer sletta (verifisert tom)", " stitched files deleted (verified empty)"),
    ("Sy-boksen er AV — slå på med knappen på kameraet til «ventar på syoppgåver»",
     "The stitch box is OFF — turn it on with the camera button («waiting for stitching tasks»)")
    ,
    (" mapper i kø — camera syr (~40 s per bilete), resultat i stitch/ på kortet",
     " folders queued — the camera stitches (~40 s per image), result in stitch/ on the card"),
    ("ingen nye å sy — alle PIC_-mapper finst allereie i stitch/",
     "nothing new to stitch — every PIC_ folder already exists in stitch/"),
    ("sy-kø stoppa", "stitch queue stopped"),
    ("fann ikkje SD-kort", "SD card not found"),
    ("ukjent handling", "unknown action"),
    ("handling manglar", "missing action"),
    ("ukjent lagringssti", "unknown storage path"),
    ("slår av kameraet om 0,5 s", "powering the camera off in 0.5 s"),
    ("kalibrering starta (", "calibration started ("),
    (" — ca 4–7 min", " — approx 4–7 min"),
    ("setur ISO ", "setting ISO "),
    (" — les av status om ~45 s", " — read status back in ~45 s"),
    ("notat lagd i ", "note saved in "),
    ("tom eller for kort dikteringstekst", "empty or too short dictation text"),
    ("ingen PIC_-mappe på kortet enno", "no PIC_ folder on the card yet"),
    ("notat ikkje bekrefta på kortet — sjå loggen", "note not confirmed on the card — see the log"),
]
_tx_sorted = sorted(TX_PHRASES, key=lambda p: -len(p[0]))

def tx(s):
    if SPRAAK["val"] != "en" or not isinstance(s, str):
        return s
    for no, en in _tx_sorted:
        if no in s:
            s = s.replace(no, en)
    return s

def tx_obj(o):
    if isinstance(o, str):
        return tx(o)
    if isinstance(o, dict):
        return {k: tx_obj(v) for k, v in o.items()}
    if isinstance(o, list):
        return [tx_obj(v) for v in o]
    return o


def utfor(name, arg=None):
    if _tl["gang"] and name in ("picture", "burst", "rec_start", "live_start"):
        return 409, {"error": "timelapse køyrer — manuelt fangst/LIVE er sperra"}
    if _manuell["open"] and name in ("live_start", "rec_start"):
        return 409, {"error": "manuell eksponering open — ☀️ Auto (eller 📷 bilete)"}
    if name == "picture":
        r = osc_send("_takePicture", piksel_payload(), timeout=60)
        if r.get("state") == "inProgress":
            threading.Thread(target=vent_async, args=(r.get("sequence"),
                             "8K-bilde"), daemon=True).start()
        return (200 if r.get("state") in ("done", "inProgress") else 502), r
    if name == "burst":
        # Burst er IKKJE dokumentert saman med raw — køyrer JPEG her uansett
        # formatval (ytting + 10 rá DNG-filer er uansett meningslaust).
        p = {"origin": PIC_ORIGIN, "stiching": PIC_STITCH, "delay": 0,
             "burst": {"enable": True, "count": 10}}
        r = osc_send("_takePicture", p, timeout=60)
        if r.get("state") == "inProgress":
            threading.Thread(target=vent_async, args=(r.get("sequence"),
                             "Bildeburst ×10"), daemon=True).start()
        return (200 if r.get("state") in ("done", "inProgress") else 502), r
    if name == "rec_start":
        r = osc_send("_startRecording", REC_PAYLOAD, timeout=60)
        if r.get("state") in ("done", "inProgress"):
            _rec["on"] = True
        return (200 if r.get("state") in ("done", "inProgress") else 502), r
    if name == "rec_stop":
        r = osc_send("_stopRecording", {}, timeout=90)
        if r.get("state") in ("done", "inProgress"):
            _rec["on"] = False
        if r.get("state") == "inProgress":
            threading.Thread(target=vent_async, args=(r.get("sequence"),
                             "Opptak stoppet"), daemon=True).start()
        return (200 if r.get("state") in ("done", "inProgress") else 502), r
    if name == "nivell_live":
        if _rec["on"]:
            return 409, {"error": "videoopptak pågår — bussen er oppteken"}
        d = nivell_live()
        if d is None:
            return 502, {"error": "feila å lesa IMU — prøv igjen (eller bruk målebiletet under)"}
        return 200, d
    if name == "nivell_mal":
        if _rec["on"]:
            return 409, {"error": "videoopptak pågår — nivå målast i det"}
        p = {"origin": dict(PIC_ORIGIN), "stiching": dict(PIC_STITCH), "delay": 0}
        _, for_dom = nyaste_gyrofil()
        r = osc_send("_takePicture", p, timeout=60)
        if r.get("state") not in ("done", "inProgress"):
            return 502, r
        if r.get("state") == "inProgress":
            threading.Thread(target=vent_async, args=(r.get("sequence"),
                             "Målebilete"), daemon=True).start()
        threading.Thread(target=nivell_mal_loop, args=(for_dom,),
                         daemon=True).start()
        return 200, {"melding": "tek målebilete — nivå kjem om ca 20–40 s"}
    if name == "live_start":
        r = osc_send("_startLive", LIVE_PAYLOAD, timeout=90)
        return (200 if r.get("state") == "done" else 502), r
    if name == "live_stop":
        r = osc_send("_stopLive", {}, timeout=60)
        return (200 if r.get("state") == "done" else 502), r
    if name == "gyro_cal":
        return 200, osc_send("_gyroCalibration", None, timeout=60)
    if name == "time_change":
        return 200, osc_send("_systemTimeChange", None, timeout=60)
    if name == "power_off":
        # start_power_off er i live i control_center (L3293). Kameraet dør
        # midt i svaret — clienten får ikkje respons, og det er OK.
        threading.Timer(0.5, lambda: osc_send("_powerOff", None, timeout=30)).start()
        return 200, {"melding": "slår av kameraet om 0,5 s"}
    if name == "sys_info":
        ut = {}
        # _version/_getSN er døde namn (finst i config, ikkje i dispatch)
        for cmd, key in (("_queryState", "tilstand"),
                         ("_getSysSetting", "sys")):
            r = osc_send(cmd, None, timeout=15)
            ut[key] = r.get("results") or r
        return 200, ut
    if name == "geo_check":
        d = geo_sjekk()
        return (200 if "error" not in d else 502), d
    if name == "blc_reset":
        return 200, osc_send("_calibrationBlc", {"reset": True}, timeout=60)
    if name == "blc_run":
        r = osc_send("_calibrationBlc", None, timeout=60)
        if r.get("state") == "inProgress":
            threading.Thread(target=vent_async, args=(r.get("sequence"),
                             "BLC-kalibrering"), daemon=True).start()
        return 200, r
    if name == "speedtest":
        path = _state_cache["save_path"]
        if not path:
            return 409, {"error": "ingen bærbar disk i kameraet"}
        r = osc_send("_storageSpeedTest", {"path": path}, timeout=60)
        if r.get("state") == "inProgress":
            threading.Thread(target=vent_async, args=(r.get("sequence"),
                             "Diskhastighetstest"), daemon=True).start()
        return 200, r
    if name == "set_storage":
        p = (arg or {}).get("path", "")
        gyldige = [e.get("path") if isinstance(e, dict) else e
                   for e in _state_cache["entries"]]
        if p not in gyldige:
            return 400, {"error": "ukjent lagringssti"}
        return 200, osc_send("_changeStoragePath", {"path": p}, timeout=40)
    if name == "read_bilde":
        c = hent_config(fersk=True, med_bilde=True)
        return 200, {"state": "done", "oppdatert": [p for p in BILDEPARAM
                                                    if p in c["values"]]}
    if name == "box_status":
        return 200, box_status()
    if name == "box_stitch":
        return box_stitch_start()
    if name == "box_stop":
        r = osc_stitch("stitcher.stop_task_list")
        return 200, {"melding": ("sy-kø stoppa" if r.get("state") == "done"
                                 else json.dumps(r, ensure_ascii=False)[:200])}
    if name == "box_mode_off":
        if box_status().get("modus") != "på":
            return 409, {"error": "Sy-boksen er allereie AV"}
        r = osc_stitch("stitcher.stop_stitching_box", timeout=40)
        logg("Sy-boks: bad om å forlæte sy-modus")
        return 200, {"melding": ("Sy-maskina er stoppa. Viser skjermen på kameraet framleis "
                                 "symodus, trykk den fysiske knappen éin gong for nullstilling."
                                 if r.get("state") == "done"
                                 else json.dumps(r, ensure_ascii=False)[:200])}
    if name == "box_rydd":
        st = box_status()
        if st.get("modus") == "på":
            return 409, {"error": "Sy-modus er PÅ — sletting krev at du slår han AV først (⏏)"}
        vol = st.get("vol") or nover_pakke()
        if not vol:
            return 502, {"error": "fann ikkje SD-kort"}
        r = indeks_henta("/mnt/media_rw/%s/stitch" % vol, "127.0.0.1", 0)
        filer = [x["namn"] for x in r.get("rader", []) if x["namn"].endswith(".dng")]
        if not filer:
            return 200, {"melding": "stitch/ er tom frå før"}
        s = osc_send("_startShell", {"cmd": "sync; rm -f " + " ".join(
            "'/mnt/media_rw/%s/stitch/%s'" % (vol, f) for f in filer[:120])}, timeout=40)
        logg("Media: slettar %d sydde filer i stitch/" % len(filer))
        for _ in range(12):
            time.sleep(2)
            r2 = indeks_henta("/mnt/media_rw/%s/stitch" % vol, "127.0.0.1", 0)
            if not [x for x in r2.get("rader", []) if x["namn"].endswith(".dng")]:
                return 200, {"melding": "%d sydde filer sletta (verifisert tom)" % len(filer)}
        return 502, {"error": "sletting ikkje bekrefta ennå — sjå loggen"}
    if name == "voice_note":
        text = ((arg or {}).get("text") if isinstance(arg, dict) else "") or ""
        for farleg in "'\"`$\\;|&<>":
            text = text.replace(farleg, " ")
        text = " ".join(text.split())[:600]
        if len(text) < 2:
            return 400, {"error": "tom eller for kort dikteringstekst"}
        st = box_status()
        vol = st.get("vol") or nover_pakke()
        if not vol:
            return 502, {"error": "fann ikkje SD-kort"}
        r = indeks_henta("/mnt/media_rw/%s" % vol, "127.0.0.1", 1)
        picar = sorted(x["namn"] for x in r.get("rader", [])
                       if x["namn"].startswith("PIC_"))
        if not picar:
            return 409, {"error": "ingen PIC_-mappe på kortet enno"}
        sist = picar[-1]
        with open("/tmp/voice_note.txt", "w") as f:
            f.write("%s  %s\n" % (time.strftime("%H:%M:%S"), text))
        osc_send("_startShell", {"cmd":
                 "cat /data/ubuntu/tmp/voice_note.txt >> '/mnt/media_rw/%s/%s/notat.txt'"
                 % (vol, sist)}, timeout=30)
        for _ in range(8):
            time.sleep(1.5)
            rr = indeks_henta("/mnt/media_rw/%s/%s" % (vol, sist), "127.0.0.1", 2)
            if any(x["namn"] == "notat.txt" for x in rr.get("rader", [])):
                logg("Røyst: notat skrive til %s (%d teikn)" % (sist, len(text)))
                return 200, {"melding": "notat lagd i %s" % sist}
        return 502, {"error": "notat ikkje bekrefta på kortet — sjå loggen"}
    if name == "voice_log":
        m = ((arg or {}).get("melding") if isinstance(arg, dict) else "") or ""
        m = " ".join(str(m).split())[:220]
        if m:
            logg("Røyst: " + m)
            return 200, {"ok": True}
        return 400, {"error": "tom melding"}
    return 404, {"error": "ukjent handling"}


def sett_val(props, raw):
    cfg = VERDI.get(props)
    if not cfg:
        return 400, {"error": f"egenskap {props} er ikke styrbar"}
    t = cfg["type"]
    try:
        if t in ("range", "select"):
            v = int(raw)
            if t == "range" and not (cfg["min"] <= v <= cfg["max"]):
                return 400, {"error": "verdi utenfor gyldig område"}
            if t == "select" and v not in [o[0] for o in cfg["opts"]]:
                return 400, {"error": "verdi ikke i tillatt liste"}
        elif t == "toggle":
            v = 1 if raw in (1, "1", True, "true", "on") else 0
        elif t == "bool":
            v = True if raw in (1, "1", True, "true", "on") else False
        else:
            return 400, {"error": "intern feil"}
    except (ValueError, TypeError):
        return 400, {"error": "ugyldig tallverdi"}
    if props == "long_shutter":
        def _lang_lukkar():
            try:
                if v < 0:
                    manuell_lukk()
                else:
                    manuell_opne(iso=_manuell.get("iso") or 10, lang=v)
            except Exception as e:
                logg("lang-lukkar trad krasja: %s" % str(e)[:100])
        threading.Thread(target=_lang_lukkar, daemon=True).start()
        return 200, {"state": "done",
                     "melding": ("lang lukker AV — auto/kort gjenopprettast (~30 s)"
                                 if v < 0 else
                                 "setur lang lukker %d s — sok om ~45 s" % v)}
    r = osc_send("_setOptions", {"property": props, "value": v}, timeout=15)
    if r.get("state") == "done":
        _cfg_cache["values"][props] = v
        logg(f"{cfg['label']} → {v}")
    return (200 if r.get("state") == "done" else 502), r


# --------------------------------- nettside -----------------------------------
INDEX = """<!doctype html>
<html lang="nb"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Insta360 Pro — styringspanel</title>
<style>
:root{color-scheme:dark}
body{font-family:system-ui,sans-serif;background:#101418;color:#e6edf3;margin:0;padding:1.2rem}
h1{font-size:1.2rem;margin:0 0 .8rem}
h2{font-size:.95rem;margin:1.4rem 0 .5rem;color:#8b98a5;letter-spacing:.03em}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:.6rem}
.card{background:#1a2129;border:1px solid #2c3542;border-radius:10px;padding:.7rem}
.card .k{font-size:.68rem;text-transform:uppercase;letter-spacing:.05em;color:#8b98a5}
.card .v{font-size:1.15rem;margin-top:.15rem}
.ok{color:#3fb950}.warn{color:#d29922}.err{color:#f85149}
fieldset{border:1px solid #2c3542;border-radius:10px;margin:.6rem 0;padding:.7rem 1rem;background:#151b22}
legend{font-size:.8rem;color:#8b98a5;padding:0 .4rem}
.row{display:flex;align-items:center;gap:.6rem;padding:.28rem 0;flex-wrap:wrap}
.row label{flex:0 0 220px;font-size:.88rem}
.row select{background:#0d1117;color:#e6edf3;border:1px solid #2c3542;border-radius:6px;padding:.3rem .5rem}
.row input[type=range]{flex:1;max-width:280px}
.row .cur{font-size:.8rem;color:#8b98a5;min-width:52px}
.hint{font-size:.72rem;color:#8b98a5;font-style:italic}
.chips{display:flex;gap:.35rem;flex-wrap:wrap}
.chip{font-size:.72rem;border-radius:99px;padding:.15rem .6rem;border:1px solid #2c3542;color:#8b98a5}
.chip.sant{color:#3fb950;border-color:#238a3a}
#stage{max-width:1100px;background:#000;border:1px solid #2c3542;border-radius:10px;overflow:hidden;position:relative;aspect-ratio:2/1;margin-top:.6rem}
#stage img{width:200%;max-width:none;display:block;cursor:grab;user-select:none}
#stage2{max-width:640px;background:#000;border:1px solid #2c3542;border-radius:10px;overflow:hidden;margin-top:.5rem}
#stage2 img{width:100%;display:block}
table.filer{width:100%;border-collapse:collapse;font-size:.85rem;margin-top:.4rem}
table.filer td{padding:.25rem .5rem;border-bottom:1px solid #222a35}
table.filer a{color:#58a6ff;text-decoration:none}
.bar{display:flex;gap:.5rem;margin:.9rem 0 .3rem;flex-wrap:wrap}
button{background:#21262d;color:#e6edf3;border:1px solid #30363d;border-radius:8px;padding:.5rem .9rem;font-size:.88rem;cursor:pointer}
button.gronn{background:#238636;border-color:#2ea043}
button.roed{background:#da3633;border-color:#f85149}
button.blaa{background:#1f6feb;border-color:#388bfd}
button:disabled{opacity:.4;cursor:default}
#logg{max-width:1100px;background:#0d1117;border:1px solid #2c3542;border-radius:10px;padding:.6rem .8rem;font-family:ui-monospace,monospace;font-size:.78rem;white-space:pre-wrap;max-height:180px;overflow:auto;margin-top:.6rem}
details{margin-top:.8rem;font-size:.78rem}
pre{background:#0d1117;border:1px solid #2c3542;border-radius:8px;padding:.6rem;overflow:auto;max-height:300px}
.bremser{background:#4d2d00;border:1px solid #d29922;border-radius:8px;padding:.5rem .8rem;margin:.5rem 0;font-size:.85rem}
select.sel{background:#0d1117;color:#e6edf3;border:1px solid #2c3542;border-radius:6px;padding:.3rem .5rem}
.fare{border:1px solid #5a1e1e;border-radius:10px;background:#180d0f;padding:.4rem .8rem .8rem;margin-top:.6rem;max-width:1100px}
</style></head><body>
<h1>📷 Insta360 Pro <span id="fw" style="color:#8b98a5"></span></h1>
<div id="sikring"></div>
<div class="grid" id="sensorer"></div>
<div id="msglinje" hidden style="padding:.5rem .8rem;border-radius:8px;border:1px solid #2c3542;background:#0d1117;font-size:.9rem;margin:.3rem 0"></div>
<div class="bar" style="margin-top:.6rem">
 <label style="align-self:center;font-size:.95rem;color:#8b98a5"><b>Modus</b></label>
 <select id="modus" class="sel" style="font-size:.95rem">
  <option value="foto" selected>📸 Foto</option>
  <option value="video">🎬 Video</option>
  <option value="timelapse">⏱ Timelapse</option>
  <option value="live">👁 Live</option>
  <option value="surv">🦉 Overvaking</option>
  <option value="innstillinger">⚙️ Innstillinger</option>
 </select>
 <select id="lang" class="sel" style="font-size:.95rem" title="Språk / Language" onchange="settSprak(this.value)">
  <option value="nn" selected>🇳🇴 nynorsk</option>
  <option value="en">🇬🇧 English</option>
 </select>
 <span class="hint" style="align-self:center">Sida viser berre det som gjeld modus.</span>
</div>

<div id="sec-foto"><h2>📸 Foto</h2>
<div class="bar">
 <button id="pic" class="gronn">📸 8K-bilde</button>
 <button id="burst">⚡ Burst ×10</button>
 <button id="mic" onclick="voiceCmd()" title="Trykk, sei ein kommando (PC-røystetenar må køyre)">🎤 Røyst</button>
 <select id="fmt1" class="sel" onchange="setFmt(this.value)" title="Filformat for nyaste skot">
  <option value="jpeg" selected>JPEG</option><option value="raw">RAW (DNG)</option>
 </select>
 <select id="wb1" class="sel" onchange="setWb(this.value)" title="Kvitbalanse">
  <option value="0" selected>WB auto</option><option value="1">2700 K</option><option value="6">3200 K</option><option value="2">4000 K</option><option value="3">5000 K</option><option value="4">6500 K</option><option value="5">7500 K</option>
 </select>
</div>
<span class="hint">Biletet er ferdig når ny mappe dukkar opp under Medier (ca. 20–30 s). <b>RAW (DNG)</b> lagrar 6 ubehandla fiskeauge-DNG-ar per skot — sym dei anten her med 🧵-knappen (innebygd engine, ~40 s) eller heime med <code>insta360</code>-pipen. <b>WB</b> krev manuell økt (firmaturen nektar kvitbalanse i ståande auto) — ISO/lukar tekast frå siste kalibrering.</span>
<div class="bar">
 <button onclick="boxStitch()">🧵 Sy alle på kortet (i kameraet)</button>
 <button onclick="boxStop()">⏹ Stopp sy-kø</button>
 <button onclick="boxModeOff()">⏏ Ut av sy-modus</button>
 <button onclick="boxRydd()">🗑 Slett sydde filer</button>
 </div>
<div id="boxinfo" class="hint">Sy-boks: sjekkar…</div></div>
<div id="sec-video"><h2>🎬 Videoopptak</h2>
<div class="bar">
 <button id="rec" class="roed">⏺ Start opptak</button>
</div>
<span class="hint">Video går inntil du trykker ■. Manuell lukartid gjeld ikkje video — Auto-EV functionerar.</span></div>

<div id="sec-ekspo"><h2>🔭 Eksponering</h2>
<div class="bar">
 <label style="align-self:center;font-size:.85rem;color:#8b98a5">Auto-EV:</label>
 <select id="preset" class="sel">
  <option value="astro">Lyssterk — EV +2 (auto-ISO opp)</option>
  <option value="svakt">Lysere — EV +1</option>
  <option value="auto">Auto — nullstill</option>
 </select>
 <button id="presetknapp">Sett preset</button>
 <span class="hint" style="align-self:center">Enkel justering: kameraet bestemmer fortsatt lukertiden.</span>
</div>
</div><div id="sec-manuell"><div class="bar">
 <label style="align-self:center;font-size:.85rem;color:#8b98a5">Manuell:</label>
 <label style="align-self:center;font-size:.85rem">ISO <select id="expoiso" class="sel">
  <option value="1">ISO 100</option><option value="2">ISO 125</option><option value="3">ISO 160</option><option value="4">ISO 200</option><option value="5">ISO 250</option><option value="6">ISO 320</option><option value="7">ISO 400</option><option value="8">ISO 500</option><option value="9">ISO 640</option><option value="10" selected>ISO 800</option><option value="11">ISO 1000</option><option value="12">ISO 1250</option><option value="13">ISO 1600</option><option value="14">ISO 2000</option><option value="15">ISO 2500</option><option value="16">ISO 3200</option><option value="17">ISO 4000</option><option value="18">ISO 5000</option><option value="19">ISO 6400</option>
 </select></label>
 <label style="align-self:center;font-size:.85rem">Lukertid <select id="expolang" class="sel">
  <optgroup label="Lange — stativ (long)">
   <option value="L1">1 s</option><option value="L2">2 s</option><option value="L4">4 s</option><option value="L6">6 s</option><option value="L8" selected>8 s</option><option value="L10">10 s</option><option value="L15">15 s</option><option value="L20">20 s</option><option value="L25">25 s</option><option value="L30">30 s</option>
  </optgroup>
  <optgroup label="Korte — daglys (uten ND)">
   <option value="V14">1/10 s</option><option value="V16">1/20 s</option><option value="V18">1/30 s</option><option value="V21">1/60 s</option><option value="V23">1/100 s</option><option value="V25">1/160 s</option><option value="V27">1/250 s</option><option value="V29">1/400 s</option><option value="V31">1/640 s</option><option value="V33">1/1000 s</option><option value="V36">1/2000 s</option><option value="V39">1/4000 s</option><option value="V42">1/8000 s</option>
  </optgroup>
 </select></label>
 <button id="expoman" class="gronn">🌌 Slå på manuell</button>
 <button id="expoauto">☀️ Auto</button>
 <span id="expostatus" class="hint" style="align-self:center"></span>
</div>
<span class="hint">Ekte lukertid 1–30 s + ISO (bevist 23.12). Krever egen intern forhåndsvisning — LIVE og linsevisning er sperret mens manuell står på. Stativ obligatorisk ved lang lukartid. Stjernehimmel: ISO 1600–6400 + 15–25 s. LED-lyset styrer du berre frå OLED-menyen på sjølve kameraet.</span></div>

<div id="sec-brukkalib"><h2>🎯 Lagra kalibrering</h2>
<div class="bar">
 <select id="kalprev" class="sel"><option value="">— inga lagra kalibrering enno —</option></select>
 <button id="kalpbruk">✅ Bruk</button>
 <span class="hint" id="kalpinfo"></span>
</div>
<div class="hint">Lagra oppsett kjem frå 🧪 Autokalibrering (under ⚙️ Innstillinger). «Bruk» aktiverer ISO/lukar/kvitbalanse med ein gong i Foto — i Timelapse fyller den ut eksponeringa for heile serien.</div>
</div>
<div id="sec-tl"><h2>⏱ Timelapse</h2>
<div class="bar">
 <select id="tlmode" class="sel">
  <option value="bilete">Bildeserie (sys sammen i etterkant)</option>
  <option value="video">Videoopptak (komprimeres etterpå)</option>
 </select>
 <label style="align-self:center;font-size:.85rem">Intervall <input id="tlintervall" type="number" value="60" min="20" max="600" style="width:4.5rem;background:#0d1117;color:#e6edf3;border:1px solid #2c3542;border-radius:6px;padding:.3rem"> s</label>
 <label style="align-self:center;font-size:.85rem">Varighet <input id="tlvarighet" type="number" value="30" min="1" max="600" style="width:4.5rem;background:#0d1117;color:#e6edf3;border:1px solid #2c3542;border-radius:6px;padding:.3rem"> min</label>
 <label style="align-self:center;font-size:.85rem">Lang eksposisjon <select id="tllang" class="sel">
  <option value="0" selected>auto</option><option value="2">2 s</option><option value="4">4 s</option><option value="6">6 s</option><option value="8">8 s</option><option value="10">10 s</option><option value="15">15 s</option><option value="20">20 s</option><option value="25">25 s</option><option value="30">30 s</option>
 </select></label>
 <label style="align-self:center;font-size:.85rem">ISO <select id="tliso" class="sel">
<option value="1">ISO 100</option><option value="2">ISO 125</option><option value="3">ISO 160</option><option value="4" selected>ISO 200</option><option value="5">ISO 250</option><option value="6">ISO 320</option><option value="7">ISO 400</option><option value="8">ISO 500</option><option value="9">ISO 640</option><option value="10">ISO 800</option><option value="11">ISO 1000</option><option value="12">ISO 1250</option><option value="13">ISO 1600</option><option value="14">ISO 2000</option><option value="15">ISO 2500</option><option value="16">ISO 3200</option><option value="17">ISO 4000</option><option value="18">ISO 5000</option><option value="19">ISO 6400</option>
 </select></label>
 <select id="fmt2" class="sel" onchange="setFmt(this.value)" title="Filformat for serien">
  <option value="jpeg" selected>JPEG</option><option value="raw">RAW (DNG)</option>
 </select>
 <select id="wb2" class="sel" onchange="setWb(this.value)" title="Kvitbalanse for heile serien">
  <option value="0" selected>WB auto</option><option value="1">2700 K</option><option value="6">3200 K</option><option value="2">4000 K</option><option value="3">5000 K</option><option value="4">6500 K</option><option value="5">7500 K</option>
 </select>
 <button id="tlstart" class="gronn">▶ Start timelapse</button>
 <button id="tlstopp" class="roed" hidden>⏹ Stopp</button>
</div>
<div id="tlstatus" class="hint"></div>
<span class="hint">Korteste intervall 20 s. Lang eksposisjon låser samme innstilling for hele serien (intervall blir automatisk minst eksponering + 15 s). Alt går tilbake til AUTO når serien er ferdig.</span>

</div><div id="sec-live"><h2>👁 Live</h2>
<div class="bar">
 <button id="live" class="blaa">▶ Live 360 i nettleser</button>
 <button id="zoom" hidden>🔍 Zoom</button>
 <button id="liveurl" class="blaa">🌐 Start RTMP-strøm</button>
</div>
<div id="stage"><img id="frame" hidden></div>
</div><div id="sec-linser"><div class="bar">
 <label style="align-self:center;font-size:.85rem;color:#8b98a5">Enkeltlinse:</label>
 <select id="lensvelger" class="sel">
  <option value="1">Linse 1</option><option value="2">Linse 2</option>
  <option value="3">Linse 3</option><option value="4">Linse 4</option>
  <option value="5">Linse 5</option><option value="6">Linse 6</option>
 </select>
 <button id="lensknapp" class="blaa">👁 Vis linseutsnitt</button>
 <span class="hint" style="align-self:center">1–4 = veggene, 5 = tak, 6 = gulv. Magenta-striper = linse 4</span>
</div>
<div id="stage2" hidden><img id="lensframe"></div>

</div><div id="sec-surv"><h2>🦉 Overvaking</h2>
<div class="bar">
 <button id="survstart" class="gronn">▶ Start overvaking</button>
 <button id="survstop" class="roed" hidden>⏹ Stopp</button>
 <label style="align-self:center;font-size:.85rem;color:#8b98a5">Kensitivitet <input id="survsens" type="range" min="5" max="100" value="20" style="max-width:140px"><span class="cur" id="survsensverdi"></span></label>
 <label style="align-self:center;font-size:.85rem;color:#8b98a5">Kuleson <input id="survkuleson" type="number" value="45" min="5" max="3600" style="width:4.5rem;background:#0d1117;color:#e6edf3;border:1px solid #2c3542;border-radius:6px;padding:.3rem"> s</label>
 <label style="align-self:center;font-size:.85rem;color:#8b98a5"><input type="checkbox" id="surv8k" checked style="accent-color:#238636"> 📸 8K-foto per hending</label>
</div>
<div id="survstatus" class="hint"></div>
<span class="hint">Kameraet vakar åleine: lågpirs forhåndsvisning heile tida, tek panorabilede ved rørsle og kjenner att (på kameraet, utan nett) kva det var — <b>person</b>, <b>fugle</b>, <b>dyr</b>, <b>køretøy</b> eller <b>anna</b>. Overvaking tek preview-ressursen: timelapse, autokalibrering og manuell eksponering er utelukka medan ho går. LIVE kan framleis opnast samstundes. Bruk ladekabel ved lengre vakt.</span>
<div class="bar" style="margin-top:.8rem">
 <b style="font-size:.9rem">Hendingar</b>
 <button id="survtom" class="roed">🗑 Tøm galleri</button>
</div>
<div id="survgalleri" class="hint">Lastar …</div>

</div><div id="sec-kalib"><h2>🧪 Autokalibrering</h2>
<div class="bar">
 <label style="align-self:center;font-size:.85rem;color:#8b98a5">Scenario</label>
 <select id="kalbscen" class="sel">
  <option value="auto" selected>Auto — mål lyset og vel sjølv</option>
  <option value="dagslys">Dagslys — AUTO + måling (firmaturen set lynrask lukkar)</option>
  <option value="hurtig">Hurtig — AUTO for å fange rørsle</option>
  <option value="morgen">Morgen — AUTO + måling ved vindauge</option>
  <option value="skumring">Skumring — AUTO, manuell stige om for mørkt</option>
  <option value="rom">Kvardagsrom — AUTO, manuell stige om for mørkt</option>
  <option value="natt">Mørkt — manuelle lange eksponeringar</option>
 </select>
 <button id="kalb" class="gronn">🧪 Kjør autokalibrering</button>
 <button id="kalbstop" class="roed" hidden>⏹ Stopp</button>
</div>
<div class="hint">Firmwaren ignorerer kort lukkartid på bilete — <b>AUTO er den raskaste og trygaste eksponeringa</b> og tek biletet før rørslar merkjast. Kalibreringa tek difor først eitt AUTO-måleskot: er eksponeringa god, er du ferdig (ca 2 min). Berre i mørke køyrer den manuelle stigen med ISO + lang lukkar (opp til 25 s) + kvitbalanse. Vel <b>Auto</b> i tvil — han klassifiserer sjølv.</div>
<div id="kalblogg" style="font-family:ui-monospace,monospace;font-size:.78rem;white-space:pre-wrap;max-width:900px"></div></div>
<div id="sec-media"><h2>🗂 Medier og SD-kort</h2>
<div class="bar">
 <button id="filerknapp">📁 Bla i filene</button>
 <span id="filsti" class="hint"></span>
 <button onclick="window.open(FILE_URL,'_blank')">↗ Åpen filbeholder (nedlasting)</button>
</div>
<div id="filiste"></div>
<div class="fare">
 <div class="bar" style="margin-top:.6rem">
  <button id="tomknapp" class="roed">🗑 Tøm alle opptak</button>
  <button id="formatknapp">🧽 Formater SD-kort</button>
 </div>
 <span class="hint">Fare-sone: «Tøm» sletter alle PIC_/VID_-mapper (bekreftes med andre klikk). «Formater» krever at du skriver ordet FORMAT — kortet blir som nytt. Sletting går via kameraets eget system og kontrolleres etterpå; opptak må stoppes først.</span>
</div>

</div><div id="sec-innstill"><h2>⚙ Innstillingar</h2>
<div id="ekspostrip" class="hint" style="font-size:.95rem">–</div>
<div class="bar"><button onclick="lesBilde()">🔎 Hent gjeldende bildeverdier (starter preview ~30 s)</button></div>
<div id="kontroller"><span class="hint">Laster …</span></div>
<div class="row"><label>Lagringsenhet</label>
 <select id="storage" class="sel"></select>
 <button onclick="setStorage()">Bytt enhet</button></div>
<div class="bar">
 <button onclick="aksjon('gyro_cal','Gyrokalibrering — hold kameraet helt i ro!')">🧭 Gyrokalibrering</button>
 <button onclick="aksjon('blc_run','BLC = svartnivåkalibrering: KAMERAET MÅ VERE HEILT MØRK — linsekapp på og gerne i esken! Fastvaren sjekkar ikkje mørket. ~60 sekund.')">🌑 Kjør BLC (linsekapp!)</button>
 <button onclick="aksjon('blc_reset','Nullstiller BLC-kalibreringen…')">🔆 Nullstill BLC</button>
 <button onclick="geoSjekk()">🔭 Geometri-sjekk</button>
 <button onclick="sysInfo()">📋 Systeminfo</button>
 <button onclick="powerOff()">🛑 Slå av kameraet</button>
 <button onclick="aksjon('time_change','Sender tidsoppdatering (gyro-RTC starter på nytt)…')">🕐 Oppdater klokke/gyro-RTC</button>
 <button onclick="aksjon('speedtest','Måler hastigheten på SD-kortet…')">⚡ SD-hastighetstest</button>
</div>
<div id="sdinfo" class="hint">SD-kort: les…</div>

</div><div id="sec-logg"><h2>📋 Logg</h2>
<div id="logg">…</div>
<details><summary>Rå tilstand (JSON)</summary><pre id="raw"></pre></details>
<details style="margin:.8rem 0;border:1px solid #2c3542;border-radius:8px;background:#0d1117">
<summary style="padding:.6rem .8rem;cursor:pointer;font-size:.9rem;color:#8b98a5">ℹ️ Hjelp — knappene og innstillingene</summary>
<div style="padding:0 .8rem .8rem;font-size:.85rem;line-height:1.5">
<p><b>📸 8K-bilde</b> — ett 360-bilde (6 linser + sydd fil). <b>⚡ Burst</b> — 3 bilder med noen sekunder mellom. <b>⏺ Opptak</b> — video til du trykker ■. <b>▶ Live 360</b> — levende forhåndsvisning (ca. 30 s oppstart, tar alle ressurser).</p>
<p><b>Auto-EV</b> — rask lysjustering uten å låse noe: kameraet styrer fortsatt lukertiden, men lyfter (+1/+2) eller nullstiller eksponeringen.</p>
<p><b>Manuell eksponering</b> — HER BESTEMMER DU lukartid og ISO. Lange lukarar 1–30 s (stativ) eller korte 1/10–1/8000 s (daglys). ISO 100–6400 — talet i menyen er den <i>røynde</i> ISO-en (ISO 800 = det gamle fastnummeret 10). Kameraet åpner en intern forhåndsvisning mens manuell står på — da er LIVE og linsevisning sperret til du trykker ☀️ Auto. Lang lukartid KRAVER stativ. Eksempel stjernehimmel: ISO 10 + 20 s → 🌌 → 📸. Eksempel dagslys: korteste valg (1 s) + ISO 6 — det finnes ingen ND-filter i kameraet.</p>
<p><b>Timelapse</b> — kameraet tar stillbilder etter skjema, du setter sammen videoen i etterkant. <i>Intervall</i> = sekunder mellom skuddene (min 20). <i>Varighet</i> = minutter med skyting. <i>Lang eksposisjon</i> = 0 gir AUTO på hvert skudd; 2–30 s gir låst manuell innstilling på HELE serien. <i>ISO</i> brukes kun sammen med lang eksposisjon. Eksempel skyer: auto + 20 s + 30 min ≈ 90 bilder → ved 24 fps blir dette ca. 4 s video (tiden går 1440× raskere). Eksempel nattehimmel: 15 s + ISO 10 + 60 s intervall + 60 min ≈ 55 bilder (ca. 1,4 GB).</p>
<p><b>Enkeltlinse</b> — én linse om gangen (1–4 = veggene, 5 = tak, 6 = gulv). Kan ikke kombineres med LIVE eller timelapse.</p>
<p><b>Medier</b> — bla i SD-kortet; PIC_ = bilder (origin_0..5.jpg = de 6 opprinnelige linsebildene, thumbnail.jpg = hurtigvisning), VID_ = video. ✕ ved siden av en mappe sletter den. <b>Tøm</b> fjerner alle opptak, <b>Formater</b> nullstiller hele kortet.</p>
<p><b>🧪 Autokalibrering</b> — kameraet tek 6–9 testbilete med ulik ISO/lukartid (og til slutt ulik kvitbalanse), måler kor lyst og klårt kvart bilete er, og vel det beste settet for <i>nettopp dette rommet</i>. «Nattehimmel» gir oppsett for svakeaste moglege lys — køyr den <i>utandørs</i> under fotografering, ikkje innandørs. Kalibreringa endar med at innstillinga står aktiv — trykk ☀️ Auto når du er ferdig.</p>
<p><b>Modus-menyen</b> øvst gøymer alt som ikkje høyrer til — i Foto ser du biletknappane + manuell eksponering, i Timelapse berre seriestyring, osb.</p>
<p><b>🧵 Sy-boks</b> — kameraet syr bileta sjølve på sin innebygde Tegra-engine: slå på sy-modus med knappen på kameraet (OLED: «ventar på syoppgåver»), trykk så «Sy alle på kortet». Kvar PIC_-mappe blir ein 7680×3840 RAW-DNG i <i>stitch/</i> på kortet (~40 s per bilete, allereie syde mapper hoppar over). Opptak og andre kommandoar er sperra medan modusen står på — slå av att med knappen.</p>
<p><b>Fartøy-regler:</b> Én aktiv økt om gangen — 409-melding betyr at noe annet kjører. Manuell modus og serier holder kameraet i "våk" eksponeringstilstand; alt går automatisk tilbake til AUTO. Kameraets LED-lys styreres bare fra OLED-menyen på selve kameraet.</p>
</div>
</details>
</div>
<script>
const $=id=>document.getElementById(id);
const FILE_URL='http://'+location.hostname+':8000/mnt/media_rw/';
let CAP=null, liveImg=null, zoomet=false, lastLogg='';
const fmt=d=>d==null?'–':d;
function kort(k,v,klasse){return `<div class="card"><div class="k">${k}</div><div class="v ${klasse||''}">${v}</div></div>`;}
function mmss(s){if(s==null)return '–';const m=Math.floor(s/60);return m>=60?`${Math.floor(m/60)}t ${m%60}m`:`${m} min`;}
async function poll(){
 try{
  const s=await (await fetch('/api/status')).json();
  try{
   const e=await (await fetch('/api/expo')).json(); const a=e.avlest||{};
   ['fmt1','fmt2'].forEach(i=>{const x=$(i);if(x&&document.activeElement!==x)x.value=e.fmt||'jpeg';});
   if(e.open&&a.wb!=null){['wb1','wb2'].forEach(i=>{const x=$(i);if(x&&document.activeElement!==x)x.value=String(a.wb);});}
   else if(!e.open){['wb1','wb2'].forEach(i=>{const x=$(i);if(x&&document.activeElement!==x)x.value='0';});}
   try{const k=await (await fetch('/api/kort')).json();const sd=$('sdinfo');if(sd)sd.textContent=(k.fri_gb==null)?'SD-kort: les…':'SD-kort: '+k.fri_gb+' GB ledig · '+(k.brukt_pct!=null?k.brukt_pct+' % brukt':'—');}catch(err){}
   const v=(CAP&&CAP.verdier)||{};
   const wbv=v.wb!=null?(WBT[v.wb]!=null?WBT[v.wb]:('idx '+v.wb)):'–';
   $('ekspostrip').textContent=e.open
    ?('🎛 Gjeldande eksponering: MANUELL — ISO '+(ISOT[a.iso_value]||'?')+' · lukar '+(a.long_shutter>0?(a.long_shutter+' s'):('parameter '+(a.shutter_value||'?')))+' · kvitbalanse '+wbv+' (kalibrerte verdiar — sjå panelet under)')
    :('☀️ AUTO-eksponering — ingen manuelløkt aktiv · kvitbalanse '+wbv);
  }catch(e){}
  const g=[];
  g.push(kort('Batteri', s.battery!=null?Math.round(s.battery)+'%'+(s.charging?' ⚡':''):'–', s.battery>40?'ok':s.battery>15?'warn':'err'));
  g.push(kort('Tilstand', fmt(s.cam_state)+(s.preview?` (preview ×${s.preview})`:''), s.ok?'':'err'));
  const nv=s.nivell;
  const mal=`<br><button style="font-size:10px;padding:1px 6px;margin-top:3px" onclick="malImu()" ${_malande?'disabled':''}>${_malande?'⏳ måler…':'⚡ Mål (IMU)'}</button> <button style="font-size:10px;padding:1px 6px;margin-top:3px" onclick="aksjon('nivell_mal')">📷 Bilete</button>`;
  g.push(kort('Nivå', nv?((nv.grader<1?'✅':nv.grader<3?'⚠️':'❌')+' '+nv.grader.toFixed(1)+'°'+(nv.levande?' · live':'')+`<br><span style="font-size:10px;opacity:.55">${nv.mappe}</span>`+mal):'– ikkje målt endnu'+mal, !nv?'':nv.grader<1?'ok':nv.grader<3?'warn':'err'));
  g.push(kort('GPS', fmt(s.gps_txt), s.gps>=2?'ok':'warn'));
  g.push(kort('Mikrofon', fmt(s.mic)+(s.mic_spatial?' · romlig':'')));
  g.push(kort('Igjen opptakstid', mmss(s.rec_left_sec)));
  g.push(kort('Tidløse-bilder', fmt(s.tl_count)));
  g.push(kort('Veltevifte', fmt(s.fan_level)));
  g.push(kort('Systemdisk', s.storage_free?(s.storage_free/1e9).toFixed(1)+' GB':'–'));
  g.push(kort('Lagringsbane', s.save_path? s.save_path.split('/').pop():'<span class=warn>ingen bærbar disk</span>'));
  $('sensorer').innerHTML=g.join('');
  $('raw').textContent=JSON.stringify(s.raw||{},null,1);
  $('fw').textContent='fw '+fmt(s.fw);
  const fyll=$('storage'); const nå=fyll.value;
  const ents=(s.entries||[]).map(e=>typeof e==='string'?{path:e,name:e}:e);
  fyll.innerHTML=ents.map(e=>{const fr=e.free!=null?` — ${Math.round(e.free/1024)} GB fri`:'';return `<option value="${e.path}">${e.name||e.path}${fr}${e.test?' · testet':''}</option>`;}).join('')||'<option value="">(ingen enhet)</option>';
  if(ents.some(e=>e.path===nå))fyll.value=nå;
  $('sikring').innerHTML=s.sikring?'<div class="bremser">⚠️ Sikring aktiv: pauser kommunikasjon noen minutter for å beskytte kameraet mot låsing.</div>':'';
  const lg=await (await fetch('/api/log')).json();
  if(lg.join('\\n')!==lastLogg){lastLogg=lg.join('\\n');$('logg').textContent=lastLogg||'(tom)';}
  if(liveImg&&s.cam_state!=='forhåndsvisning'&&!s.ok){}
 }catch(e){$('sensorer').innerHTML=kort('Dashboard','utilgjengelig','err');}
}
function byggPanel(){
 const box=$('kontroller'); box.innerHTML='';
 for(const gruppe of CAP.grupper){
  const fs=document.createElement('fieldset');
  fs.innerHTML=`<legend>${gruppe.navn}</legend>`;
  for(const post of gruppe.poster){
   const cur=CAP.verdier[post.p];
   const mangler=cur==null;
   const row=document.createElement('div'); row.className='row';
   let styre='';
   if(post.type==='select'){
    const val=mangler?post.opts[0][0]:+cur;
    styre=`<select data-p="${post.p}">${post.opts.map(([v,l])=>`<option value="${v}" ${v===val?'selected':''}>${l}</option>`).join('')}</select>`;
    if(mangler)styre+=`<span class="hint">🔎 nåværende: ukjent</span>`;
   }else if(post.type==='range'){
    const val=mangler?0:+cur;
    styre=`<input type="range" min="${post.min}" max="${post.max}" value="${val}" data-p="${post.p}"><span class="cur">${val}</span><button data-send="${post.p}">Bruk</button>`;
    if(mangler)styre+=`<span class="hint">🔎 ukjent</span>`;
   }else{
    const på=post.type==='bool'?(cur===true):(cur===1||cur===true);
    styre=`<button data-tgl="${post.p}" class="${på?'gronn':''}">${cur==null?'?':(på?'På':'Av')}</button>`;
   }
   row.innerHTML=`<label>${post.label}</label>${styre}`;
   fs.appendChild(row);
  }
  box.appendChild(fs);
 }
 const rb=CAP.les_bare||{}; const sf=rb.supportedFunctions||{};
 const chips=[];
 for(const [k,v] of Object.entries(sf)) chips.push(`<span class="chip ${v?'sant':''}">${k}</span>`);
 for(const [k,v] of Object.entries(rb)) if(k!=='supportedFunctions'&&v!=null) chips.push(`<span class="chip">${k}: ${typeof v==='boolean'?(v?'ja':'nei'):v}</span>`);
 const f=document.createElement('fieldset');
 f.innerHTML=`<legend>Enhetskraft og lesebare verdier</legend><div class="chips">${chips.join('')}</div>`;
 box.appendChild(f);
 box.querySelectorAll('select[data-p]').forEach(s=>s.onchange=()=>sett(s.dataset.p,+s.options[s.selectedIndex].value));
 box.querySelectorAll('input[type=range][data-p]').forEach(s=>s.oninput=()=>s.nextElementSibling.textContent=s.value);
 box.querySelectorAll('button[data-send]').forEach(b=>b.onclick=()=>{
   const s=b.previousElementSibling.previousElementSibling; sett(s.dataset.p,+s.value);});
 box.querySelectorAll('button[data-tgl]').forEach(b=>b.onclick=()=>{
   const på=b.classList.contains('gronn'); sett(b.dataset.tgl, på?0:1);});
}
async function setFmt(v){try{const d=await (await fetch('/api/format',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({mime:v})})).json();if(d.error){msg('Format: '+d.error);return;}['fmt1','fmt2'].forEach(i=>{const e=$(i);if(e)e.value=v;});msg(v==='raw'?'RAW (DNG) valt: 6 ubehandla filer per skot, sys i Studio (Burst er JPEG).':'JPEG-format valt.');}catch(e){msg('Format: nettverksfeil');}}
async function setWb(v){try{const d=await (await fetch('/api/expo',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({handling:'wb',wb:+v})})).json();if(d.error){msg('WB: '+d.error);return;}msg(d.melding);setTimeout(()=>{try{lastConfig(true);}catch(e){}},9000);}catch(e){msg('WB: nettverksfeil');}}
async function lastConfig(fersk){
 CAP=await (await fetch('/api/config'+(fersk?'?fersk=1':''))).json(); byggPanel();
}
async function lesBilde(){
 const b=event.target; b.disabled=true; b.textContent='…leser billedverdier (preview oppe ~25 s)';
 try{const r=await (await fetch('/api/action/read_bilde',{method:'POST'})).json();
  if(r.state!=='done')alert('Kamera: '+JSON.stringify(r).slice(0,200));
 }catch(e){alert('Feil: '+e);}
 b.disabled=false; b.textContent='🔎 Hent gjeldende billedverdier (starter preview ~25 s)';
 lastConfig(false); poll();
}
const RØYST = 'http://10.101.164.201:8095';
async function voiceCmd(){
 const b = document.getElementById('mic');
 const l = t => {
  msg(t);
  fetch('/api/action/voice_log', {method: 'POST',
   headers: {'Content-Type': 'application/json'},
   body: JSON.stringify({melding: t})}).catch(() => {});
 };
 b.disabled = true; b.textContent = '🎤 Lyttar…';
 try {
  const r = await (await fetch(RØYST + '/ptt?secs=8')).json();
  if (r.error) l('Røyst: ' + r.error);
  else if (!r.tekst) l('Røyst: høyrde ingenting');
  else {
   const k = r.kommando ? (' → ' + r.kommando) : '';
   l('Røyst: «' + r.tekst + '»' + k);
   poll();
  }
 } catch (e) { l('Røystetenar svarte ikkje (start ~/insta360-work/voice)'); }
 b.disabled = false; b.textContent = '🎤 Røyst';
}
async function sett(p,v){
 try{const r=await (await fetch('/api/set',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({property:p,value:v})})).json();
  if(r.state!=='done')alert('Kameraet sa nei: '+JSON.stringify(r).slice(0,160));
  else if(r.melding)msg(r.melding);
  poll();
 }catch(e){alert('Feil: '+e);}
}
let _malande=0;
async function malImu(){if(_malande)return;_malande=1;poll();
 try{const r=await (await fetch('/api/action/nivell_live',{method:'POST'})).json();
  if(r.error)alert('IMU-måling: '+(typeof r.error==='string'?r.error:JSON.stringify(r.error)));
 }catch(e){alert('Feil: '+e);}
 _malande=0; setTimeout(poll,800);}
async function geoSjekk(){
 try{const r=await (await fetch('/api/action/geo_check',{method:'POST'})).json();
  alert(r.error?('Geometri-feil: '+r.error):('Linsegeometri: '+r.status+'  (hash '+r.hash+')'));
 }catch(e){alert('Feil: '+e);}}
async function sysInfo(){
 try{const r=await (await fetch('/api/action/sys_info',{method:'POST'})).json();
  const t=JSON.stringify(r,null,1); alert(t.length>3000?t.slice(0,3000)+'\\n…(klipp)':t);
 }catch(e){alert('Feil: '+e);}}
async function powerOff(){
 if(!confirm('Slår AV kameraet heilt. Pågåande import/overføring dør.\\n\\nFortsetje?'))return;
 try{await fetch('/api/action/power_off',{method:'POST'});}catch(e){/* kameraet dør midt i svaret */}
 alert('Kameraet slår seg av no.');poll();}
async function aksjon(n,meld){
if(meld&&!confirm(meld+'\\n\\nKjør?'))return;
try{const r=await (await fetch('/api/action/'+n,{method:'POST'})).json();
 if(r.state==='error'&&r.error)alert('Kamera: '+(typeof r.error==='string'?r.error:r.error.code+' '+r.error.description));
 else if(r.error)alert('Kamera: '+(typeof r.error==='string'?r.error:JSON.stringify(r.error)));
 setTimeout(poll,1500);
}catch(e){alert('Feil: '+e);}
}
async function setStorage(){const p=$('storage').value;
 try{const r=await (await fetch('/api/action/set_storage',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path:p})})).json();
  if(r.state==='error')alert('Kamera: '+JSON.stringify(r).slice(0,160));poll();}catch(e){alert(e);}}
async function boxPoll(){
try{const r=await (await fetch('/api/action/box_status',{method:'POST'})).json();
const e=$('boxinfo');if(!e)return;
if(r.modus==='av')e.textContent='Sy-boks: AV — slå på med kamera-knappen («ventar på syoppgåver») for å sy i kameraet';
else if(r.modus==='på'){const t=r.teljar||{};
e.innerHTML='Sy-boks: PÅ · ferdig '+(t.ferdig||0)+' · underveis '+(t.underveis||0)+' · i kø '+(t.ventar||0)+(t.feila?(' · feila '+t.feila):'')+(r.siste&&r.siste.length?(' · siste: '+r.siste.map(s=>s.m.replace('PIC_','')+'='+s.state).join(', ')):'')+(r.vol&&t.ferdig?(' · 📥 <a href="http://'+location.hostname+':8000/mnt/media_rw/'+r.vol+'/stitch/" target="_blank" style="color:#7aa2f7">stitch/</a>'):'');}
else e.textContent='Sy-boks: '+(r.feil||'veit ikkje');
}catch(e){const el=$('boxinfo');if(el)el.textContent='Sy-boks: ingen svar';}}
setInterval(boxPoll,5000);
async function boxStitch(){
if(!confirm(t('Kameraet syr alle PIC_-mapper som ikkje er sydde frå før, på sin eigen Tegra-engine (~40 s per bilete). Resultat: RAW-DNG i stitch/ på kortet. Opptak er sperra medan modusen står på. Kjør?')))return;
try{const r=await (await fetch('/api/action/box_stitch',{method:'POST'})).json();
alert(r.error?('Sy-boks: '+r.error):(r.melding||JSON.stringify(r).slice(0,200)));boxPoll();}catch(e){alert('Feil: '+e);}}
async function boxStop(){
if(!confirm(t('Stoppet sy-køen i kameraet. Framdrift i jobben som går no, går tapt.')))return;
try{const r=await (await fetch('/api/action/box_stop',{method:'POST'})).json();
alert(r.melding||JSON.stringify(r).slice(0,200));boxPoll();}catch(e){alert('Feil: '+e);}}
async function boxModeOff(){
if(!confirm(t('Kameraet går ut av symodus (tilsvarar å trykke på knappen fysisk). Opptak blir ledig att. Kjør?')))return;
try{const r=await (await fetch('/api/action/box_mode_off',{method:'POST'})).json();
alert(r.melding||r.error||JSON.stringify(r).slice(0,200));boxPoll();}catch(e){alert('Feil: '+e);}}
async function boxRydd(){
if(!confirm(t('Sletter alle sydde .dng-filene i stitch/ på SD-kortet. Verifiser at du har lasta dei ned først. Kjør?')))return;
try{const r=await (await fetch('/api/action/box_rydd',{method:'POST'})).json();
alert(r.melding||r.error||JSON.stringify(r).slice(0,200));boxPoll();}catch(e){alert('Feil: '+e);}}
$('pic').onclick=()=>aksjon('picture','Tar 8K-panorabilde — ferdigvarsel kommer i loggen (~30-60 s).');
$('burst').onclick=()=>aksjon('burst','Tar burst med 10 bilder.');
$('rec').onclick=()=>{
 if($('rec').dataset.on){aksjon('rec_stop','Stopper opptaket — kameraet avslutter skriting (~minutt).');$('rec').textContent='⏺ Start opptak';delete $('rec').dataset.on;$('rec').className='roed';}
 else{aksjon('rec_start','Starter opptak (4K origin + lydspor).');$('rec').textContent='⏹ Stop opptak';$('rec').dataset.on='1';$('rec').className='';}
};
$('liveurl').onclick=()=>{
 if($('liveurl').dataset.on){aksjon('live_stop','Stopper RTMP-strømmen');$('liveurl').textContent='🌐 Start RTMP-strøm';$('liveurl').dataset.on='';}
 else{aksjon('live_start','Starter RTMP-strøm — spill den av med vlc rtmp://'+location.hostname+':1935/live/live');$('liveurl').textContent='⏹ Stopp RTMP-strøm';$('liveurl').dataset.on='1';}
};
$('live').onclick=()=>{
 if(liveImg){liveImg.src='';liveImg.remove();liveImg=null;$('zoom').hidden=true;$('live').textContent='▶ Live 360 i nettleser';return;}
 $('live').textContent='…starter preview (~30 s)';
 liveImg=new Image(); liveImg.src='/live.mjpg?t='+Date.now();
 $('stage').appendChild(liveImg);
 $('frame').style.display='none';  // statisk stub med same id — unngå duplikat
 liveImg.style.width='100%';
 $('zoom').hidden=false;
 $('live').textContent='⏹ Stopp live'; msg('Heile 360-visninga — bruk 🔍 for å zoome og dra.');
};
$('zoom').onclick=()=>{
 if(!liveImg)return;
 zoomet=!zoomet;
 liveImg.style.width=zoomet?'200%':'100%';
 $('zoom').textContent=zoomet?'🔍 Heil visning':'🔍 Zoom';
 if(!zoomet)liveImg.style.transform='';
};
{let drag=false,x0=0,off=0;const st=$('stage');
 st.addEventListener('pointerdown',e=>{drag=true;x0=e.clientX-off;st.setPointerCapture(e.pointerId);});
 st.addEventListener('pointermove',e=>{if(!drag||!liveImg)return;
  off=e.clientX-x0;const max=liveImg.width-st.clientWidth;
  off=Math.max(-max,Math.min(0,off));liveImg.style.transform='translateX('+off+'px)';});
 st.addEventListener('pointerup',()=>drag=false);}
function msg(t, feil){const m=$('msglinje'); m.textContent=t;
 m.style.color=feil?'#f85149':'#3fb950'; m.hidden=false;
 clearTimeout(msg._t); msg._t=setTimeout(()=>m.hidden=true, 15000);}
let lensImg=null;
$('lensknapp').onclick=()=>{
 if(lensImg){lensImg.src='';lensImg.remove();lensImg=null;$('stage2').hidden=true;
  $('lensknapp').textContent='👁 Vis denne retninga (linse-utsnitt)';return;}
 const n=$('lensvelger').value;
 $('lensknapp').textContent='…startar rå straum for linse '+n+' (~30 s)';
 lensImg=new Image(); lensImg.src='/live_lens.mjpg?lens='+n+'&t='+Date.now();
 $('stage2').hidden=false; $('stage2').appendChild(lensImg); lensImg.id='lensframe';
 $('lensknapp').textContent='⏹ Stopp linse '+n;
};
function stor(n){if(n==null)return '';if(n>1048576)return (n/1048576).toFixed(1)+' MB';
 if(n>1024)return (n/1024).toFixed(0)+' KB';return n+' B';}
async function visFiler(q){
 q=q||{};
 $('filiste').innerHTML='<span class="hint">Listar opp …</span>';
 $('filsti').textContent=q.mapke?(q.vol+' / '+q.mapke):(q.vol||'— volum på kortet');
 const p=new URLSearchParams(); if(q.vol)p.set('vol',q.vol); if(q.mapke)p.set('mapke',q.mapke);
 let d; try{d=await (await fetch('/api/filer?'+p)).json();}catch(e){$('filiste').textContent='nettverksfeil';return;}
 if(d.error){$('filiste').innerHTML='<span class="hint">'+d.error+'</span>';return;}
 let h='<div class="bar">';
 if(q.vol)h+='<button class="fb" data-v="" data-m="">← Volum</button>';
 if(q.mapke)h+='<button class="fb" data-v="'+q.vol+'" data-m="">← Fangstar</button>';
 h+='</div><table class="filer">';
 for(const r of d.rader){
  h+='<tr>';
  if(r.mappe){
   if(q.vol)h+='<td><a href="#" class="fm" data-v="'+q.vol+'" data-m="'+r.namn+'">🗀 '+r.namn+'</a></td>';
   else h+='<td><a href="#" class="fm" data-v="'+r.namn+'" data-m="">🗀 '+r.namn+'</a></td>';
   h+='<td>'+(q.vol&&r.namn.match(/^(?:PIC|VID)_/)?'<button class="slettkn" data-m="'+r.namn+'" style="background:#3a1216;border:1px solid #da3633;color:#f85149;border-radius:6px;padding:.12rem .5rem;font-size:.75rem;cursor:pointer">✕ slett</button>':'')+'</td><td>'+r.dato+'</td>';
  }else{
   const ico=r.namn.match(/jpg$/i)?'🖼':(r.namn.match(/mp4$/i)?'🎬':(r.namn.match(/dng$/i)?'🎞':'📄'));
   h+='<td><a href="'+r.url+'" target="_blank">'+ico+' '+r.namn+'</a></td><td>'+stor(r.storrelse)+'</td><td>'+r.dato+'</td>';
  }
  h+='</tr>';
 }
 $('filiste').innerHTML=h+'</table>';
 $('filiste').querySelectorAll('a.fm,button.fb').forEach(a=>{
  a.onclick=(e)=>{e.preventDefault();
   visFiler({vol:a.dataset.v,mapke:a.dataset.m});};
 });

   $('filiste').querySelectorAll('button.slettkn').forEach(b=>{
     b.onclick=async ev=>{ev.preventDefault();
       const no=Date.now();
       if(!b.dataset.arm||no-+b.dataset.arm>6000){b.dataset.arm=no;b.textContent='⚠ trykk igjen';
         setTimeout(()=>{if(b.isConnected&&b.dataset.arm&&no-+b.dataset.arm>=0){delete b.dataset.arm;b.textContent='✕ slett';}},6000);return;}
       b.disabled=true;b.textContent='…';
       const d=await mediaPost({handling:'slett',mappe:b.dataset.m});
       msg(d.melding||('FEIL: '+(d.error||'')));visFiler({vol:q.vol});};
   });
}
async function mediaPost(b){try{const r=await fetch('/api/media',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)});return await r.json();}catch(e){return{error:'nettverksfeil'}}}
let armT=0;
$('tomknapp').onclick=async()=>{
 const b=$('tomknapp');
 if(armT&&Date.now()-armT<6000){armT=0;b.disabled=true;b.textContent='…tømmer';
  const d=await mediaPost({handling:'tøm',bekreft:true});b.disabled=false;
  msg(d.melding||('FEIL: '+(d.error||'')));b.textContent='🗑 Tøm alle opptak';
  visFiler({});}
 else{armT=Date.now();b.textContent='⚠ ALT SLETTES — trykk igjen for å bekrefte';
  setTimeout(()=>{if(armT){armT=0;b.textContent='🗑 Tøm alle opptak';}},6000);}
};
$('formatknapp').onclick=async()=>{
 const v=prompt('Formatering sletter ALT på SD-kortet. Skriv ORDEN for å bekrefte:');
 if(!v)return;
 if(v.trim()!=='FORMAT'){msg('avbrutt — feil bekreftelsesord',true);return;}
 const b=$('formatknapp');b.disabled=true;b.textContent='…formatterer (kan ta 2 min)';
 const d=await mediaPost({handling:'format',bekreft:'FORMAT'});
 msg(d.melding||('FEIL: '+String(d.error||'').slice(0,200)));
 b.disabled=false;b.textContent='🧽 Formater SD-kort';visFiler({});
};
$('filerknapp').onclick=()=>visFiler({});
$('tlstart').onclick=async()=>{
 const b={mode:$('tlmode').value, intervall:+$('tlintervall').value,
          varighet:+$('tlvarighet').value, lang:+$('tllang').value, iso:+$('tliso').value};
 $('tlstart').disabled=true;
 try{
  const r=await fetch('/api/timelapse/start',{method:'POST',
   headers:{'Content-Type':'application/json'},body:JSON.stringify(b)});
  const d=await r.json();
  msg(d.melding||('FEIL: '+(d.error||'ukjent')));
 }catch(e){msg('nettverksfeil');}
 $('tlstart').disabled=false; tlPoll();
};
$('tlstopp').onclick=async()=>{
 try{const d=await (await fetch('/api/timelapse/stopp',{method:'POST'})).json(); msg(d.melding||'stoppa');}catch(e){}
 tlPoll();
};
async function tlPoll(){
 try{
  const d=await (await fetch('/api/timelapse/status')).json();
  const s=$('tlstatus');
  if(d.gang){
   $('tlstart').hidden=true; $('tlstopp').hidden=false;
   const m=Math.floor(d.att_s/60), sek=String(d.att_s%60).padStart(2,'0');
   const tel=d.total?(d.skutt+'/'+d.total+' bilete · '):'';
   s.innerHTML='⏱ '+tel+d.tilstand+' · <b>'+m+':'+sek+'</b> att'+(d.feil?(' · ⚠ '+d.feil):'');
  }else{
   $('tlstart').hidden=false; $('tlstopp').hidden=true;
   if(d.tilstand && d.tilstand!=='iddande')
     s.textContent='Timelapse '+d.tilstand+(d.feil?(' · '+d.feil):'');
  }
 }catch(e){}
}
tlPoll(); setInterval(tlPoll,4000);
$('presetknapp').onclick=async()=>{
 $('presetknapp').textContent='…setur preset';
 try{
  const r=await fetch('/api/preset',{method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify({preset:$('preset').value})});
  const d=await r.json();
  msg(d.melding||('FEIL: '+((d.steg||[]).join(' | ')||d.error)));
  if ($('preset').value==='auto') $('expostatus').textContent='';
 }catch(e){msg('nettverksfeil under preset');}
 $('presetknapp').textContent='Sett preset';
};
$('expoman').onclick=async()=>{
 $('expoman').disabled=true; $('expoman').textContent='…opnar preview';
 try{
  const r=await fetch('/api/expo',{method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify(Object.assign({handling:'set', iso:+$('expoiso').value},
    $('expolang').value[0]=='L'?{lang:+$('expolang').value.slice(1)}:{shutter:+$('expolang').value.slice(1)}))});
  const d=await r.json();
  if (r.ok){
   const a=d.avlest||{};
   if(a.iso_value!=null)
    $('expostatus').textContent='MANUELL: '+(a.long_shutter>0?('lukar '+a.long_shutter+' s'):('lukarparameter '+a.shutter_value))+', ISO '+(ISOT[a.iso_value]||a.iso_value);
   else $('expostatus').textContent='…sender til kamera, stadfestast om ~45 s';
   msg(d.melding||'Manuell eksponering aktiv — LIVE er no sperra');
  } else msg('FEIL: '+(d.error||'ukjend')+' '+((d.steg||[]).join(' | ')),true);
 }catch(e){msg('nettverksfeil');}
 $('expoman').disabled=false; $('expoman').textContent='🌌 Slå på manuell';
};
$('expoauto').onclick=async()=>{
 try{
  const d=await (await fetch('/api/expo',{method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify({handling:'auto'})})).json();
  $('expostatus').textContent=''; msg(d.melding||'auto attende');
 }catch(e){msg('nettverksfeil');}
};
poll(); setInterval(poll,5000); lastConfig(false);
const WBT={0:"auto",1:"2700K",6:"3200K",2:"4000K",3:"5000K",4:"6500K",5:"7500K"};
const ISOT={"1":"100","2":"125","3":"160","4":"200","5":"250","6":"320","7":"400","8":"500","9":"640","10":"800","11":"1000","12":"1250","13":"1600","14":"2000","15":"2500","16":"3200","17":"4000","18":"5000","19":"6400"};
const MODAR={foto:["sec-foto","sec-ekspo","sec-manuell","sec-brukkalib"],
 video:["sec-video","sec-ekspo"],
 timelapse:["sec-tl","sec-brukkalib"],
 live:["sec-live","sec-linser"],
 surv:["sec-surv","sec-logg"],
 innstillinger:["sec-kalib","sec-media","sec-innstill","sec-logg"]};
function settModus(){const m=$('modus').value;
 ['sec-foto','sec-video','sec-ekspo','sec-manuell','sec-tl','sec-live','sec-linser','sec-surv','sec-media','sec-kalib','sec-brukkalib','sec-innstill','sec-logg']
  .forEach(x=>{$(x).style.display=(MODAR[m]||[]).includes(x)?'':'none';});
 try{localStorage.setItem('modus',m);}catch(e){}
 if(m==='foto'||m==='timelapse')kalpHent();}
$('modus').onchange=settModus;
try{const lm=localStorage.getItem('modus');if(lm&&MODAR[lm]&&MODAR[lm].length)$('modus').value=lm;}catch(e){}
settModus();

let KALP={oppsett:[]};
async function kalpHent(){
 try{KALP=await (await fetch('/api/kalib/lagret')).json();}catch(e){KALP={oppsett:[]};}
 const sel=$('kalprev'); sel.innerHTML='';
 const opp=KALP.oppsett||[];
 if(!opp.length){sel.innerHTML='<option value="">— inga lagra kalibrering enno —</option>';
  $('kalpinfo').textContent='Køyr 🧪 Autokalibrering under ⚙️ Innstillinger først.';return;}
 for(const o of opp){const el=document.createElement('option');el.value=o.scenario;
  el.textContent=(o.iso_idx===-1)?(o.navn+' — AUTO ('+o.dato+')'):(o.navn+': ISO '+o.iso+' + '+(o.eks||o.lang+' s')+', WB '+o.wb+' ('+o.dato+')');sel.appendChild(el);}
 $('kalpinfo').textContent='';
}
$('kalpbruk').onclick=async()=>{
 const o=(KALP.oppsett||[]).find(x=>x.scenario===$('kalprev').value);
 if(!o){msg('Vel eit lagra oppsett først');return;}
 const b=$('kalpbruk'); b.disabled=true;
 try{
  if($('modus').value==='timelapse'){
   if(o.iso_idx===-1){msg('«'+o.navn+'» er AUTO-oppsett — timelapse køyrer alt i auto. Ikkje å gjere.');b.disabled=false;return;}
   const L=$('tllang'), I=$('tliso');
   const harL=[...L.options].some(x=>+x.value===+o.lang);
   const harI=[...I.options].some(x=>+x.value===+o.iso_idx);
   if(harL)L.value=o.lang; if(harI)I.value=o.iso_idx;
   msg('Timelapse skrudd til '+o.navn+': ISO '+o.iso+' + '+(o.eks||o.lang+' s')+((harL&&harI)?' — start serien når du er klar':' (verdiar utanfor menyvalet er hoppa over)'));
  }else{
   const r=await (await fetch('/api/expo',{method:'POST',headers:{'Content-Type':'application/json'},
     body:JSON.stringify(o.iso_idx===-1?{handling:'auto'}:{handling:'set',iso:o.iso_idx,lang:o.lang,wb:o.wb_idx})})).json();
   msg(r.melding||('FEIL: '+String(r.error||JSON.stringify(r)||'').slice(0,160)));
   setTimeout(()=>lastConfig(true),50000);
  }
 }catch(e){msg('nettverksfeil');}
 b.disabled=false;
};
kalpHent();
let kalbT=null;
async function kalbPoll(){
 try{const d=await (await fetch('/api/calibrer')).json();
  $('kalblogg').textContent=(d.logg||[]).join('\\n')+(d.framsteg?'\\n▶ '+d.framsteg:'');
  if(!d.gang){clearInterval(kalbT);kalbT=null;$('kalb').disabled=false;$('kalbstop').hidden=true;
   kalpHent();lastConfig(true);
   if(d.resultat&&d.resultat.iso)msg('Kalibrering ferdig ('+(d.resultat.scenario||'')+') — beste: ISO '+d.resultat.iso+', '+(d.resultat.eks||d.resultat.lang+' s')+', WB '+d.resultat.wb+' (luminans '+d.resultat.luminans+'). Aktiv no.');
   else if(d.resultat&&d.resultat.error)msg('Kalibrering feila: '+d.resultat.error,true);}}catch(e){}}
$('kalb').onclick=async()=>{
 try{const r=await fetch('/api/calibrer',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify({handling:'start',scenario:$('kalbscen').value})});
  const d=await r.json();msg(d.melding||('FEIL: '+(d.error||'')));
  if(r.ok){$('kalb').disabled=true;$('kalbstop').hidden=false;if(!kalbT)kalbT=setInterval(kalbPoll,4000);kalbPoll();}
 }catch(e){msg('nettverksfeil');}};
$('kalbstop').onclick=async()=>{try{await fetch('/api/calibrer',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({handling:'stop'})});msg('stoppar etter noverande skot');}catch(e){}};

// ---------------------- overvaking ----------------------
const EMO_GRUPPE={person:'🚶',fugle:'🐦',dyr:'🐾','køretøy':'🚗',anna:'❔',ukjent:'❔'};
function visSens(){const v=+$('survsens').value;$('survsensverdi').textContent=(v/1000).toFixed(3);}
$('survsens').oninput=visSens;
async function survPost(b){try{const r=await fetch('/api/surv',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)});const d=await r.json();if(!r.ok){msg('FEIL: '+(d.error||'ukjent'),true);return null;}return d;}catch(e){msg('nettverksfeil',true);return null;}}
$('survstart').onclick=async()=>{
 $('survstart').disabled=true;
 const d=await survPost({handling:'start',sens:(+$('survsens').value)/1000,kuleson:+$('survkuleson').value,foto8k:$('surv8k').checked});
 if(d)msg(d.melding);
 $('survstart').disabled=false;survPoll();};
$('survstop').onclick=async()=>{$('survstop').disabled=true;const d=await survPost({handling:'stop'});if(d)msg(d.melding);$('survstop').disabled=false;survPoll();};
let survArmaT=0;
$('survtom').onclick=async()=>{
 const b=$('survtom');
 if(survArmaT&&Date.now()-survArmaT<6000){survArmaT=0;const d=await survPost({handling:'tom'});if(d)msg(d.melding);survPoll();}
 else{survArmaT=Date.now();b.textContent='⚠ ALT SLETTEST — trykk igjen';setTimeout(()=>{if(survArmaT){survArmaT=0;b.textContent='🗑 Tøm galleri';}},6000);}
};
function vis8k(v,m){window.open('http://'+location.hostname+':8000/mnt/media_rw/'+v+'/'+m+'/','_blank');return false;}
async function survPoll(){
 try{
  const d=await (await fetch('/api/surv')).json();
  $('survstart').hidden=d.gang;$('survstop').hidden=!d.gang;
  const temp=d.temp?(' · '+Math.round(d.temp/1000)+' °C'):'';
  const lys=d.lys!=null?(' · lys '+d.lys):'';
  let tekst;
  if(d.gang){
   tekst='🦉 <b>VAKTAR</b> — '+d.tilstand+' · '+d.rammer+' biletrammer'+temp+lys;
   if(d.feil)tekst+=' · ⚠ '+d.feil;
  }else{
   tekst='🦉 Overvaking står av';
   if(d.tilstand&&d.tilstand!=='iddande'){
    tekst+=' (sist: '+d.tilstand;
    if(d.feil)tekst+=' · '+d.feil;
    tekst+=')';
   }
  }
  $('survstatus').innerHTML=tekst;
  if(!d.gang&&d.sens!=null){const s=Math.round(d.sens*1000);if(s>=5&&s<=100)$('survsens').value=s;visSens();if(d.kuleson)$('survkuleson').value=d.kuleson;$('surv8k').checked=!!d.foto8k;}
  const g=$('survgalleri');
  const h=d.hendelser||[];
  if(!h.length){g.innerHTML='<span class="hint">Inga hendingar enno.</span>';return;}
  g.innerHTML='<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:.5rem;margin-top:.4rem">'+
   h.map(x=>{const m8=(x.pic8k&&x.pic8k!=='ja'&&d.vol)?('http://'+location.hostname+':8000/mnt/media_rw/'+(x.vol||d.vol)+'/'+x.pic8k+'/'):null;const p8=m8?m8+'pano.jpg':null;const mål=p8||('/surv_bilete?id='+x.id);return `<div class="card" style="padding:.4rem"><a href="${mål}" target="_blank" title="${p8?'8K-panorabilede (pano.jpg) på kortet':'panoramasnapp'}"><img src="/surv_bilete?id=${x.id}" style="width:100%;border-radius:6px;display:block"></a><div style="font-size:.8rem;margin-top:.3rem">${EMO_GRUPPE[x.gruppe]||'❔'} <b>${x.gruppe}</b>${x.navn?(' <span style="color:#8b98a5">('+x.navn+(x.conf?(' '+Math.round(x.conf*100)+'%'):'')+')') :''}${x.retning?(' · '+x.retning):''}${m8?(' · 📷 <a href="#" onclick="return vis8k(\\''+(x.vol||d.vol)+'\\',\\''+x.pic8k+'\\')">8K-mappe</a>'):(x.pic8k?' · 📷 8K lagra':'')} · <a href="/surv_bilete?id=${x.id}" target="_blank" style="color:#8b98a5">snap</a></div><div class="hint">${x.t}</div></div>`;}).join('')+'</div>';
 }catch(e){}
}
survPoll(); setInterval(survPoll,4000);

// ---------- i18n (nn -> en) ----------
const DICT = {"Innstillingar": "Settings", "Innstillinger": "Settings", "Medier og SD-kort": "Media and SD card", "Overvaking": "Monitoring", "Start overvaking": "Start monitoring", "Stopp": "Stop", "Logg": "Log", "Rå tilstand (JSON)": "Raw state (JSON)", "Slekting": "Deleting", "Foto": "Photo", "Video": "Video", "Timelapse": "Timelapse", "Live": "Live", "8K-bilde": "8K photo", "Bilde": "Photo", "Burst ×10": "Burst ×10", "Biletet er ferdig når ny mappe dukkar opp under Medier (ca. 20–30 s).": "The image is done when a new folder appears under Media (approx. 20–30 s).", "lagrar 6 ubehandla fiskeauge-DNG-ar per skot — sym dei anten her med 🧵-knappen (innebygd engine, ~40 s) eller heime med": "stores 6 unprocessed fisheye DNGs per shot — stitch them here with the 🧵 button (built-in engine, ~40 s) or at home with the", "-pipen.": "pipeline.", "krev manuell økt (firmaturen nektar kvitbalanse i ståande auto) — ISO/lukar tekast frå siste kalibrering.": "requires a manual session (the firmware refuses white balance in standing auto) — ISO/shutter taken from the latest calibration.", "Hent gjeldende bildeverdier (starter preview ~30 s)": "Fetch current image values (starts preview ~30 s)", "Gyrokalibrering": "Gyro calibration", "Kjør BLC (linsekapp!)": "Run BLC (lens cap!)", "Nullstill BLC": "Reset BLC", "Geometri-sjekk": "Geometry check", "Systeminfo": "System info", "Slå av kameraet": "Power off camera", "Oppdater klokke/gyro-RTC": "Update clock/gyro-RTC", "SD-hastighetstest": "SD speed test", "Sy alle på kortet (i kameraet)": "Stitch all on the card (in camera)", "Stopp sy-kø": "Stop stitch queue", "Ut av sy-modus": "Exit stitch mode", "Slett sydde filer": "Delete stitched files", "Røyst": "Voice", "Lyttar…": "Listening…",
 "Røyst: høyrde ingenting": "Voice: heard nothing",
 "Røyst: «": "Voice: «",
 "Kameraet går ut av symodus (tilsvarar å trykke på knappen fysisk). Opptak blir ledig att. Kjør?": "The camera leaves stitch mode (same as pressing the button physically). Recording becomes available again. Run?",
 "Sletter alle sydde .dng-filene i stitch/ på SD-kortet. Verifiser at du har lasta dei ned først. Kjør?": "Deletes all stitched .dng files in stitch/ on the SD card. Verify that you downloaded them first. Run?",
 "Sy-boks: AV — slå på med kamera-knappen («ventar på syoppgåver») for å sy i kameraet": "Stitch box: OFF — turn it on with the camera button («waiting for stitching tasks») to stitch in-camera", "Start opptak": "Start recording", "Stopp opptak": "Stop recording", "Live 360 i nettlesar": "Live 360 in browser", "Åpne filbrowser": "Open file browser", "Start timelapse": "Start timelapse", "Sett preset": "Apply preset", "Kjør autokalibrering": "Run auto-calibration", "Start RTMP-straum": "Start RTMP stream", "8K-foto per hending": "8K photo per event", "Tøm alle opptak": "Clear all recordings", "Formater SD-kort": "Format SD card", "Bla i filene": "Browse the files", "Vis linseutsnitt": "Show lens views", "Gøym linsevisning": "Hide lens view", "Lastar inn døyande linser…": "Loading the dying lenses…", "Lastar…": "Loading…", "Auto-EV": "Auto-EV", "Manuell eksponering": "Manual exposure", "Enkel justering: kameraet bestemmer fortsatt lukertiden.": "Simple adjustment: the camera still decides the shutter time.", "AUTO er den raskaste og trygaste eksponeringa": "AUTO is the fastest and safest exposure", "AUTO er for lyssterk, og korte manuelle lukarar blir ignorerte. Løysing: slå på nattmodus først.": "AUTO is too bright, and short manual shutters are ignored. Fix: turn on night mode first.", "Auto — mål lyset og vel sjølv": "Auto — meter the light and choose yourself", "Auto — nullstill": "Auto — reset", "Mørkt — manuelle lange eksponeringar": "Dark — manual long exposures", "Lukk nattmeny": "Close night menu", "Slå på manuell": "Turn on manual", "Lukertid": "Shutter", "Lagringsenhet": "Storage device", "Bytt eining": "Switch device", "Bytt enhet": "Switch device", "Mett oppatt": "Reset saturation", "Kvar kvadrat = 10°. Grønt = vanrett.": "Each square = 10°. Green = level.", "Dagens forskyving": "Today's shift", "Biletkvalitet": "Image quality", "Auto — fargebalanse for kvardagsrom (varmt, dempa):": "Auto — colour balance for everyday rooms (warm, muted):", "Auto — nøytral fargebalanse utandørs (magisk time):": "Auto — neutral colour balance outdoors (magic hour):", "Bildeserie (sys saman i etterkant)": "Image series (stitched together afterwards)", "Intervall": "Interval", "Varighet": "Duration", "Lang eksposisjon": "Long exposure", "Videoopptak (komprimerast etterpå)": "Video recording (compressed afterwards)", "Kortaste intervall 20 s. Lang eksposisjon låser same innstilling for heile serien (intervall blir automatisk minst eksponering + 15 s). Alt går tilbake til AUTO når serien er ferdig.": "Shortest interval 20 s. Long exposure locks the same setting for the whole series (the interval automatically becomes at least exposure + 15 s). Everything returns to AUTO when the series is done.", "Kameraet tek stillbilete etter skjema, du set saman videoen i etterkant.": "The camera takes stills on a schedule; you assemble the video afterwards.", "Intervall = sekund mellom skudda (min 20). Varighet = minutt med skyting. Lang eksposisjon = 0 gir AUTO på kvart skot; 2–30 s låser vald innstilling for HEILE serien. ISO brukast berre saman med lang eksposisjon. Døme skyer: auto + 20 s + 30 min ≈ 90 bilete → ved 24 fps blir dette ca. 4 s video (tida går 1440× raskare). Døme nattehimmel: 15 s + ISO 10 + 60 s intervall + 60 min ≈ 55 bilete (ca. 1,4 GB).": "Interval = seconds between shots (min 20). Duration = minutes of shooting. Long exposure = 0 gives AUTO on every shot; 2–30 s locks the chosen setting for the ENTIRE series. ISO is only used with long exposure. Example clouds: auto + 20 s + 30 min ≈ 90 images → at 24 fps this is about 4 s of video (time runs 1440× faster). Example night sky: 15 s + ISO 10 + 60 s interval + 60 min ≈ 55 images (approx. 1.4 GB).", "Sjå kva som rører seg — kameraet vakar åleine.": "See what moves — the camera watches on its own.", "8K-fotografering på slak nedtur etterpå.": "8K photography on a soft down-ramp afterwards.", "Kensitivitet": "Sensitivity", "Utlaust = utløysar umiddelbart. Høgare tal krev meir rørsle.": "Relaxed = triggers immediately. Higher numbers require more motion.", "Kuleson": "Motion zones", "Ingen = heile biletet. avgrensar utløysing til vald delar av 360-utsynet.": "None = the whole image. Limits triggering to chosen parts of the 360 view.", "Ingen soner (heile)": "No zones (whole frame)", "Sone 1 av 6": "Zone 1 of 6", "Sone 2 av 6": "Zone 2 of 6", "Sone 3 av 6": "Zone 3 of 6", "Sone 4 av 6": "Zone 4 of 6", "Sone 5 av 6": "Zone 5 of 6", "Sone 6 av 6": "Zone 6 of 6", "Kameraet er i ferd med å starte…": "The camera is about to start…", "Overvakinga er slått av.": "Monitoring is off.", "Startar…": "Starting…", "Overvaker": "Monitoring", "Startar nedtur…": "Starting down-ramp…", "Framleis i oppstart — prøv eit augeblink til": "Still starting up — try once more in a moment", "Overvaking krev preview — noko anna køyrer (manuell økt / timelapse / kalibrering). Stopp det først.": "Monitoring needs preview — something else is running (manual session / timelapse / calibration). Stop that first.", "Kameraet svarar ikkje": "The camera is not responding", "ingenting ennå": "nothing yet", "Bilete:": "Images:", "hending:": "event:", "Detekte med lågpirs-preview — fullt 8K-bilde tekast på slak nedtur etterpå.": "Detected with low-framerate preview — a full 8K image is taken on a soft down-ramp afterwards.", "Scenario": "Scenario", "Kvardagsrom — AUTO, manuell stige om for mørkt": "Everyday room — AUTO, manual ramp-up if too dark", "Morgen — AUTO + måling ved vindauge": "Morning — AUTO + metering by the window", "Skumring — AUTO, manuell stige om for mørkt": "Twilight — AUTO, manual ramp-up if too dark", "Nattehimmel — lågaste moglege lys (køyr utandørs!)": "Night sky — the lowest possible light (run outdoors!)", "Dagslys — AUTO + måling (firmaturen set lynrask lukar)": "Daylight — AUTO + metering (the firmware sets a very fast shutter)", "Hurtig — AUTO for å fange rørsle": "Fast — AUTO to capture motion", "Lagra oppsett kjem frå 🧪 Autokalibrering (under ⚙️ Innstillinger). «Bruk» aktiverer ISO/lukar/kvitbalanse med ein gong i Foto — i Timelapse fyller den ut eksponeringa for heile serien.": "Saved setups come from 🧪 Auto-calibration (under ⚙️ Settings). “Use” activates ISO/shutter/white balance immediately in Photo — in Timelapse it fills in the exposure for the whole series.", "inga lagra kalibrering enno — køyr 🧪 Autokalibrering under": "no saved calibration yet — run 🧪 Auto-calibration under", "Medier": "Media", "Tøm": "Clear", "Formater": "Format", "Slettefare": "Deletion warning", "Vel mappene under, trykk 💥. Sletting går via kameraet sitt eige system og blir kontrollert etterpå.": "Select the folders below, press 💥. Deletion goes through the camera’s own system and is verified afterwards.", "Framdrift": "Progress", "ingen PIC/VID-mapper på kortet": "no PIC/VID folders on the card", "ingen SD-kort i kameraet": "no SD card in the camera", "vel:": "select:", "alle": "all", "SD-kort: les…": "SD card: reading…", "Sy-boks: sjekkar…": "Stitch box: checking…", "Sy-boks:": "Stitch box:", "AV — slå på med kamera-knappen («ventar på syoppgåver») for å sy i kameraet": "OFF — turn it on with the camera button («waiting for stitching tasks») to stitch in the camera", "PÅ · ferdig": "ON · done", "underveis": "running", "i kø": "queued", "feila": "failed", "siste:": "latest:", " · i kø ": " · queued ", " · feila ": " · failed ", "ingen svar": "no reply", "veit ikkje": "unknown", "Kamera syr alle PIC_-mapper som ikkje er sydde frå før": "The camera will stitch all PIC_ folders not yet stitched", "Kamera:": "Camera:", "Manuell modus aktiv —": "Manual mode active —", "Manuell modus slått av": "Manual mode turned off", "Eksponeringsmeny": "Exposure menu", "oppdatert": "updated", "Kameraet er ikkje klar — prøv igjen": "The camera is not ready — try again", "Kameraet svarar ikkje — er dashboardet oppe?": "The camera is not responding — is the dashboard up?", "Slår AV kameraet heilt. Pågåande import/overføring dør.": "Powers the camera completely OFF. Ongoing import/transfer will die.", "Fortsetje?": "Continue?", "Lysere — EV +1": "Brighter — EV +1", "Lyssterk — EV +2 (auto-ISO opp)": "Brighter still — EV +2 (auto-ISO up)", "Sida viser berre det som gjeld modus.": "The page shows only what applies to the current mode.", "Manuell:": "Manual:", "Enkeltlinse:": "Single lens:", "Ekte lukertid 1–30 s + ISO (bevist 23.12). Krever egen intern forhåndsvisning — LIVE og linsevisning er sperret mens manuell står på. Stativ obligatorisk ved lang lukartid. Stjernehimmel: ISO 1600–6400 + 15–25 s. LED-lyset styrer du berre frå OLED-menyen på sjølve kameraet.": "True shutter 1–30 s + ISO (proven 23 Dec). Requires its own internal preview — LIVE and lens views are blocked while manual is on. Tripod mandatory for long shutter. Star sky: ISO 1600–6400 + 15–25 s. The LED light is only controlled from the camera's own OLED menu.", ". Overvaking tek preview-ressursen: timelapse, autokalibrering og manuell eksponering er utelukka medan ho går. LIVE kan framleis opnast samstundes. Bruk ladekabel ved lengre vakt.": ". Monitoring uses the preview resource: timelapse, auto-calibration and manual exposure are excluded while it runs. LIVE can still be opened at the same time. Use a charging cable for longer watches.", "Kameraet vakar åleine: lågpirs forhåndsvisning heile tida, tek panorabilede ved rørsle og kjenner att (på kameraet, utan nett) kva det var — ": "The camera watches on its own: low-framerate preview at all times, takes panoramas on motion and recognises (in-camera, offline) what it was — ", "og tek biletet før rørslar merkjast. Kalibreringa tek difor først eitt AUTO-måleskot: er eksponeringa god, er du ferdig (ca 2 min). Berre i mørke køyrer den manuelle stigen med ISO + lang lukkar (opp til 25 s) + kvitbalanse. Vel ": "and takes the photo before motion is noticed. The calibration therefore starts with one AUTO metering shot: if the exposure is good, you are done (approx. 2 min). Only in darkness does it run the manual ramp with ISO + long shutter (up to 25 s) + white balance. Choose ", "Fare-sone: «Tøm» sletter alle PIC_/VID_-mapper (bekreftes med andre klikk). «Formater» krever at du skriver ordet FORMAT — kortet blir som nytt. Sletting går via kameraets eget system og kontrolleres etterpå; opptak må stoppes først.": "Danger zone: “Clear” deletes all PIC_/VID_ folders (confirmed with a second click). “Format” requires you to type the word FORMAT — the card becomes like new. Deletion goes through the camera's own system and is verified afterwards; recordings must be stopped first.", "Korteste intervall 20 s. Lang eksposisjon låser samme innstilling for hele serien (intervall blir automatisk minst eksponering + 15 s). Alt går tilbake til AUTO når serien er ferdig.": "Shortest interval 20 s. Long exposure locks the same setting for the whole series (the interval automatically becomes at least exposure + 15 s). Everything returns to AUTO when the series is done.", "Video går inntil du trykker ■. Manuell lukartid gjeld ikkje video — Auto-EV functionerar.": "Video runs until you press ■. Manual shutter does not apply to video — Auto-EV works.", "Firmwaren ignorerer kort lukkartid på bilete — ": "The firmware ignores short shutter times for photos — ", "1–4 = veggene, 5 = tak, 6 = gulv. Magenta-striper = linse 4": "1–4 = the walls, 5 = ceiling, 6 = floor. Magenta stripes = lens 4", "— inga lagra kalibrering enno —": "— no saved calibration yet —", "i tvil — han klassifiserer sjølv.": "in doubt — it classifies by itself.", "Bildeserie (sys sammen i etterkant)": "Image series (stitched together afterwards)", "Videoopptak (komprimeres etterpå)": "Video recording (compressed afterwards)", "Dagslys — AUTO + måling (firmaturen set lynrask lukkar)": "Daylight — AUTO + metering (the firmware sets a very fast shutter)", "Hendingar": "Events", "Lastar …": "Loading …", "Laster …": "Loading …", "person": "person", "anna": "other", "fugle": "bird", "dyr": "animal", "køretøy": "vehicle", "Kameraet syr alle PIC_-mapper som ikkje er sydde frå før, på sin eigen Tegra-engine (~40 s per bilete). Resultat: RAW-DNG i stitch/ på kortet. Opptak er sperra medan modusen står på. Kjør?": "The camera will stitch all PIC_ folders not yet stitched, on its own Tegra engine (~40 s per image). Result: RAW-DNG in stitch/ on the card. Recording is blocked while the mode is on. Run?", "Stoppet sy-køen i kameraet. Framdrift i jobben som går no, går tapt.": "Stops the stitch queue in the camera. Progress in the currently running job is lost."};
Object.assign(DICT, {"Start RTMP-strøm": "Start RTMP stream", "Tøm galleri": "Clear gallery", "Åpen filbeholder (nedlasting)": "Open file browser (download)", "Videoopptak": "Video recording", "Eksponering": "Exposure", "Autokalibrering": "Auto-calibration", "Lagra kalibrering": "Saved calibrations", "Bruk": "Use", "Live 360 i nettleser": "Live 360 in browser", "Mål (IMU)": "Measure (IMU)", "Bilete": "Photo", "Fartøy-regler:": "Operational rules:"});
const DN = Object.fromEntries(Object.entries(DICT).map(([k, v]) => [k.normalize("NFC"), v]));
const DARR = Object.entries(DN).sort((a, b) => b[0].length - a[0].length);
function _hogg(s){return s.replace(/^[^\\p{L}\\p{N}]+/u, "");}
function t(s){
 if ((localStorage.getItem('sprak') || 'nn') !== 'en') return s;
 const tr = s.trim().normalize("NFC");
 let x = DN[tr]; if (x === undefined) x = DN[_hogg(tr)];
 if (x !== undefined && x !== tr) { const a = s.match(/^\\s*/)[0], b = s.match(/\\s*$/)[0]; return a + x + b; }
 for (const [no, en] of DARR) { if (no.length > 5 && s.includes(no)) s = s.split(no).join(en); }
 return s;}
function oversett(){
 if ((localStorage.getItem('sprak') || 'nn') !== 'en') return;
 const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT); const ns = [];
 while (w.nextNode()) ns.push(w.currentNode);
 ns.forEach(x => {
  if (x.parentElement && /SCRIPT|STYLE/.test(x.parentElement.tagName)) return;
  try { const v = t(x.nodeValue); if (v !== x.nodeValue) x.nodeValue = v; } catch (e) {}
 });
 document.querySelectorAll('[title]').forEach(e => {
  const v = t(e.getAttribute('title')); if (v !== e.getAttribute('title')) e.setAttribute('title', v);});}
function settSprak(v){localStorage.setItem('sprak', v);
 fetch('/api/lang', {method: 'POST', headers: {'Content-Type': 'application/json'},
  body: JSON.stringify({lang: v})}).finally(() => location.reload());}
if ($('lang')) $('lang').value = localStorage.getItem('sprak') || 'nn';
setInterval(oversett, 1500);

</script></body></html>
"""


HELP_NO = "<details style=\"margin:.8rem 0;border:1px solid #2c3542;border-radius:8px;background:#0d1117\">\n<summary style=\"padding:.6rem .8rem;cursor:pointer;font-size:.9rem;color:#8b98a5\">ℹ️ Hjelp — knappene og innstillingene</summary>\n<div style=\"padding:0 .8rem .8rem;font-size:.85rem;line-height:1.5\">\n<p><b>📸 8K-bilde</b> — ett 360-bilde (6 linser + sydd fil). <b>⚡ Burst</b> — 3 bilder med noen sekunder mellom. <b>⏺ Opptak</b> — video til du trykker ■. <b>▶ Live 360</b> — levende forhåndsvisning (ca. 30 s oppstart, tar alle ressurser).</p>\n<p><b>Auto-EV</b> — rask lysjustering uten å låse noe: kameraet styrer fortsatt lukertiden, men lyfter (+1/+2) eller nullstiller eksponeringen.</p>\n<p><b>Manuell eksponering</b> — HER BESTEMMER DU lukartid og ISO. Lange lukarar 1–30 s (stativ) eller korte 1/10–1/8000 s (daglys). ISO 100–6400 — talet i menyen er den <i>røynde</i> ISO-en (ISO 800 = det gamle fastnummeret 10). Kameraet åpner en intern forhåndsvisning mens manuell står på — da er LIVE og linsevisning sperret til du trykker ☀️ Auto. Lang lukartid KRAVER stativ. Eksempel stjernehimmel: ISO 10 + 20 s → 🌌 → 📸. Eksempel dagslys: korteste valg (1 s) + ISO 6 — det finnes ingen ND-filter i kameraet.</p>\n<p><b>Timelapse</b> — kameraet tar stillbilder etter skjema, du setter sammen videoen i etterkant. <i>Intervall</i> = sekunder mellom skuddene (min 20). <i>Varighet</i> = minutter med skyting. <i>Lang eksposisjon</i> = 0 gir AUTO på hvert skudd; 2–30 s gir låst manuell innstilling på HELE serien. <i>ISO</i> brukes kun sammen med lang eksposisjon. Eksempel skyer: auto + 20 s + 30 min ≈ 90 bilder → ved 24 fps blir dette ca. 4 s video (tiden går 1440× raskere). Eksempel nattehimmel: 15 s + ISO 10 + 60 s intervall + 60 min ≈ 55 bilder (ca. 1,4 GB).</p>\n<p><b>Enkeltlinse</b> — én linse om gangen (1–4 = veggene, 5 = tak, 6 = gulv). Kan ikke kombineres med LIVE eller timelapse.</p>\n<p><b>Medier</b> — bla i SD-kortet; PIC_ = bilder (origin_0..5.jpg = de 6 opprinnelige linsebildene, thumbnail.jpg = hurtigvisning), VID_ = video. ✕ ved siden av en mappe sletter den. <b>Tøm</b> fjerner alle opptak, <b>Formater</b> nullstiller hele kortet.</p>\n<p><b>🧪 Autokalibrering</b> — kameraet tek 6–9 testbilete med ulik ISO/lukartid (og til slutt ulik kvitbalanse), måler kor lyst og klårt kvart bilete er, og vel det beste settet for <i>nettopp dette rommet</i>. «Nattehimmel» gir oppsett for svakeaste moglege lys — køyr den <i>utandørs</i> under fotografering, ikkje innandørs. Kalibreringa endar med at innstillinga står aktiv — trykk ☀️ Auto når du er ferdig.</p>\n<p><b>Modus-menyen</b> øvst gøymer alt som ikkje høyrer til — i Foto ser du biletknappane + manuell eksponering, i Timelapse berre seriestyring, osb.</p>\n<p><b>🧵 Sy-boks</b> — kameraet syr bileta sjølve på sin innebygde Tegra-engine: slå på sy-modus med knappen på kameraet (OLED: «ventar på syoppgåver»), trykk så «Sy alle på kortet». Kvar PIC_-mappe blir ein 7680×3840 RAW-DNG i <i>stitch/</i> på kortet (~40 s per bilete, allereie syde mapper hoppar over). Opptak og andre kommandoar er sperra medan modusen står på — slå av att med knappen.</p>\n<p><b>Fartøy-regler:</b> Én aktiv økt om gangen — 409-melding betyr at noe annet kjører. Manuell modus og serier holder kameraet i \"våk\" eksponeringstilstand; alt går automatisk tilbake til AUTO. Kameraets LED-lys styreres bare fra OLED-menyen på selve kameraet.</p>\n</div>\n</details>"
HELP_EN = "<details style=\"margin:.8rem 0;border:1px solid #2c3542;border-radius:8px;background:#0d1117\">\n<summary style=\"padding:.6rem .8rem;cursor:pointer;font-size:.9rem;color:#8b98a5\">ℹ️ Help — buttons and settings</summary>\n<div style=\"padding:0 .8rem .8rem;font-size:.85rem;line-height:1.5\">\n<p><b>📸 8K photo</b> — one 360° image (6 lenses + stitched file). <b>⚡ Burst</b> — images a few seconds apart. <b>⏺ Record</b> — video until you press ■. <b>▶ Live 360</b> — live preview (approx. 30 s startup, uses all resources).</p>\n<p><b>Auto-EV</b> — quick light adjustment without locking anything: the camera still controls the shutter, but lifts (+1/+2) or resets the exposure.</p>\n<p><b>Manual exposure</b> — HERE YOU DECIDE shutter and ISO. Long exposures 1–30 s (tripod) or short 1/10–1/8000 s (daylight). ISO 100–6400 — the number in the menu is the <i>effective</i> ISO (ISO 800 = the old fixed number 10). The camera opens an internal preview while manual is on — LIVE and lens views are blocked until you press ☀️ Auto. Long shutter REQUIRES a tripod. Example star sky: ISO 10 + 20 s → 🌌 → 📸. Example daylight: shortest choice (1 s) + ISO 6 — the camera has no ND filter.</p>\n<p><b>Timelapse</b> — the camera takes stills on a schedule; you assemble the video afterwards. <i>Interval</i> = seconds between shots (min 20). <i>Duration</i> = minutes of shooting. <i>Long exposure</i> = 0 gives AUTO on every shot; 2–30 s locks the chosen setting for the ENTIRE series. <i>ISO</i> is used only together with long exposure. Example clouds: auto + 20 s + 30 min ≈ 90 frames → at 24 fps roughly 4 s of video (time runs 1440× faster). Example night sky: 15 s + ISO 10 + 60 s interval + 60 min ≈ 55 frames (approx. 1.4 GB).</p>\n<p><b>Single lens</b> — one lens at a time (1–4 = walls, 5 = ceiling, 6 = floor). Cannot be combined with LIVE or timelapse.</p>\n<p><b>Media</b> — browse the SD card; PIC_ = images (origin_0..5.jpg = the six original lens images, thumbnail.jpg = quick view), VID_ = video. ✕ next to a folder deletes it. <b>Clear</b> removes all recordings, <b>Format</b> wipes the entire card.</p>\n<p><b>🧪 Auto-calibration</b> — the camera takes 6–9 test images with different ISO/shutter (and finally different white balance), measures how bright and clean each image is, and picks the best set for <i>this exact room</i>. \"Night sky\" gives settings for the faintest possible light — run it <i>outdoors</i> while shooting, not indoors. The calibration ends with the setting active — press ☀️ Auto when done.</p>\n<p><b>The mode menu</b> at the top hides everything that does not belong — in Photo you see the capture buttons + manual exposure, in Timelapse only series control, etc.</p>\n<p><b>🧵 Stitch box</b> — the camera stitches the images itself on its built-in Tegra engine: switch on stitch mode with the button on the camera (OLED: \"waiting for stitching tasks\"), then press \"Stitch all on card\". Each PIC_ folder becomes a 7680×3840 RAW-DNG in <i>stitch/</i> on the card (~40 s per image; already stitched folders are skipped). Recording and other commands are blocked while the mode is on — switch it off again with the button.</p>\n<p><b>Operational rules:</b> One active session at a time — a 409 message means something else is running. Manual mode and series keep the camera in an \"awake\" exposure state; everything returns to AUTO automatically. The camera's LED light is controlled only from the OLED menu on the camera itself.</p>\n</div>\n</details>"
def _side():
    if SPRAAK["val"] == "en":
        return INDEX.replace(HELP_NO, HELP_EN)
    return INDEX


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="text/html; charset=utf-8"):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        from urllib.parse import urlparse as _up0
        if _up0(self.path).path in ("/", "/index.html"):
            self._send(200, _side())
        elif self.path.startswith("/api/status"):
            self._send(200, json.dumps(tx_obj(state()), ensure_ascii=False),
                       "application/json")
        elif self.path.startswith("/api/log"):
            self._send(200, json.dumps(list(RING)[:20], ensure_ascii=False),
                       "application/json")
        elif _up0(self.path).path == "/api/kalib/lagret":
            self._send(200, json.dumps({"oppsett": list(kal_laste().values())},
                                       ensure_ascii=False), "application/json")
        elif self.path.startswith("/api/config"):
            fersk = "fersk=1" in self.path
            # automatisk billedavlesning kun hvis preview allerede går
            auto = "auto" if _preview["ref"] > 0 else False
            c = hent_config(fersk=fersk, med_bilde=auto)
            self._send(200, json.dumps(
                {"grupper": GRUPPER, "verdier": c["values"],
                 "les_bare": c["les_bare"]}, ensure_ascii=False),
                "application/json")
        elif self.path.startswith("/api/calibrer"):
            code, obj = kalibrer_api({"handling": "status"})
            self._send(code, json.dumps(obj, ensure_ascii=False),
                       "application/json")
        elif self.path.startswith("/api/expo"):
            self._send(200, json.dumps(
                {"open": _manuell["open"], "avlest": _manuell["avlest"],
                 "lang": _manuell["lang"], "iso": _manuell["iso"],
                 "fmt": _fmt["mime"]},
                ensure_ascii=False), "application/json")
        elif self.path.startswith("/api/kort"):
            if _kort["txt"] is None or time.time() - _kort["ts"] >= 45:
                threading.Thread(target=kort_info, daemon=True).start()
            self._send(200, json.dumps(
                {"fri_gb": _kort["fri_gb"], "brukt_pct": _kort["brukt_pct"],
                 "raa": _kort["txt"]}, ensure_ascii=False), "application/json")
        elif self.path.startswith("/api/timelapse/status"):
            code, obj = timelapse_api("status", {})
            self._send(code, json.dumps(obj, ensure_ascii=False),
                       "application/json")
        elif self.path.startswith("/api/surv"):
            code, obj = surv_api({"handling": "status"})
            self._send(code, json.dumps(obj, ensure_ascii=False),
                       "application/json")
        elif self.path.startswith("/surv_bilete"):
            from urllib.parse import parse_qs as _pq2, urlparse as _up2
            hid = (_pq2(_up2(self.path).query).get("id") or [""])[0]
            if not _re.fullmatch(r"surv_[0-9A-Za-z_\-\.]{1,40}\.jpg", hid):
                self._send(400, "ugyldig id")
                return
            try:
                with open(SURV_BILDE + "/" + hid, "rb") as fb:
                    self._send(200, fb.read(), "image/jpeg")
            except Exception:
                self._send(404, "finst ikkje")
        elif self.path.startswith("/live.mjpg"):
            serve_mjpeg(self)
        elif self.path.startswith("/api/filer"):
            from urllib.parse import parse_qs as _pq, urlparse as _up
            qs = _pq(_up(self.path).query)
            vol = (qs.get("vol") or [""])[0]
            mapke = (qs.get("mapke") or [""])[0]
            for del_i in (vol, mapke):
                if ".." in del_i or (del_i and not all(
                        c.isalnum() or c in "-_." for c in del_i)):
                    _send_json(self, 400, {"error": "ugyldig bane"})
                    return
            vert = self.headers.get("Host", "127.0.0.1").split(":")[0]
            if vol and mapke:
                sti, nivel = "/mnt/media_rw/%s/%s" % (vol, mapke), 2
            elif vol:
                sti, nivel = "/mnt/media_rw/%s" % vol, 1
            else:
                sti, nivel = "/mnt/media_rw", 0
            _send_json(self, 200, indeks_henta(sti, vert, nivel))
        elif self.path.startswith("/live_lens.mjpg"):
            from urllib.parse import parse_qs, urlparse
            qs = parse_qs(urlparse(self.path).query)
            try:
                n = int(qs.get("lens", ["4"])[0])
            except ValueError:
                n = 4
            serve_lens(self, min(6, max(1, n)))
        else:
            self._send(404, "nei")

    def do_POST(self):
        lengde = int(self.headers.get("Content-Length") or 0)
        ruv = {}
        if lengde:
            try:
                ruv = json.loads(self.rfile.read(lengde))
            except Exception:
                pass
        if self.path.startswith("/api/surv"):
            code, obj = surv_api(ruv)
            self._send(code, json.dumps(obj, ensure_ascii=False),
                       "application/json")
        elif self.path.startswith("/api/set"):
            code, obj = sett_val(ruv.get("property", ""), ruv.get("value"))
            self._send(code, json.dumps(obj, ensure_ascii=False),
                       "application/json")
        elif self.path.startswith("/api/calibrer"):
            code, obj = kalibrer_api(ruv)
            self._send(code, json.dumps(obj, ensure_ascii=False),
                       "application/json")
        elif self.path.startswith("/api/media"):
            code, obj = media_api(ruv)
            self._send(code, json.dumps(obj, ensure_ascii=False),
                       "application/json")
        elif self.path.startswith("/api/format"):
            m = str(ruv.get("mime", ""))
            if m not in ("jpeg", "raw"):
                self._send(400, json.dumps({"error": "mime: jpeg eller raw"}))
            else:
                _fmt["mime"] = m
                try:
                    json.dump({"mime": m}, open(FMT_FIL, "w"))
                except Exception:
                    pass
                logg("Format: %s" % ("RAW DNG (6 per skot, utan sysjing)"
                                     if m == "raw" else "JPEG"))
                self._send(200, json.dumps(
                    {"melding": "format = " + m, "mime": m},
                    ensure_ascii=False), "application/json")
        elif self.path.startswith("/api/expo"):
            h = ruv.get("handling", "")
            if h == "wb":
                try:
                    vb = int(ruv.get("wb", 0))
                except (TypeError, ValueError):
                    vb = -1
                if vb not in WB_TABELL:
                    code, obj = 400, {"error": "wb: 0–6"}
                elif vb == 0:
                    manuell_lukk()
                    code, obj = 200, {"melding": "AUTO (auto kvitbalanse)",
                                      "open": False}
                else:
                    def _wbokt():
                        if _manuell["open"]:
                            iso, lang = _manuell["iso"], _manuell["lang"]
                        else:
                            iso, lang = 10, 2
                            try:
                                for e in json.load(open("/opt/dashboard/kalib.json")).values():
                                    if e.get("iso_idx", -1) > 0 and e.get("lang", 0) > 0:
                                        iso, lang = e["iso_idx"], e["lang"]
                                        break
                            except Exception:
                                pass
                        kode, svar = manuell_opne(iso=iso, lang=lang)
                        if kode != 200:
                            logg("WB-økt avvist: %s" % str(svar)[:90])
                            return
                        osc_send("_setOptions", {"property": "wb", "value": vb},
                                 timeout=25)
                        cache_bildeparam(osc_send("_getImageParam", None, timeout=20))
                        _manuell["avlest"]["wb"] = vb
                    threading.Thread(target=_wbokt, daemon=True).start()
                    code, obj = 200, {"melding": "køyrer opp manuell økt med "
                                                 "WB %s (firmaturen krev manuell "
                                                 "for WB)" % WB_TABELL[vb]}
            elif h == "auto":
                manuell_lukk()
                code, obj = 200, {"melding": "auto attende, preview lukka"}
            elif h == "set":
                if _live["proc"] is not None or _lens["proc"] is not None or _tl["gang"]:
                    code, obj = 409, {"error": "LIVE/linser/timelapse aktiv — stopp først"}
                else:
                    try:
                        iso = min(19, max(1, int(ruv.get("iso", 10))))
                        lang = int(ruv.get("lang", 0))
                        short = int(ruv.get("shutter", 0))
                        wb = ruv.get("wb")
                        wb = None if wb is None else int(wb)
                        if wb is not None and wb not in WB_TABELL:
                            raise ValueError
                        if (lang > 0) == (short > 0) or lang < 0 or short < 0:
                            raise ValueError
                        if lang and not (1 <= lang <= 60):
                            raise ValueError
                        if short and not (1 <= short <= 43):
                            raise ValueError
                    except (TypeError, ValueError):
                        code, obj = 400, {"error": "ISO 1–19 + anten lang (1–60 s) "
                                                  "eller shutter (1–43), ikkje begge"}
                    else:
                        def _appl():
                            try:
                                kode, svar = manuell_opne(iso=iso, lang=lang,
                                                          shutter=short or None)
                                if kode == 200 and wb is not None:
                                    wr = osc_send("_setOptions", {
                                        "property": "wb", "value": wb}, timeout=25)
                                    logg("WB → %s (%s)" % (
                                        WB_TABELL[wb],
                                        "ok" if wr.get("state") == "done" else "avvist"))
                                    time.sleep(0.5)
                                    cache_bildeparam(osc_send(
                                        "_getImageParam", None, timeout=20))
                            except Exception as e:
                                logg("expo-apply krasja: %s" % str(e)[:120])
                        threading.Thread(target=_appl, daemon=True).start()
                        code, obj = 200, {"melding": "setur ISO %s + %s — "
                                                     "les av status om ~45 s" % (
                                                     ISO_TABELL[iso],
                                                     str(lang) + " s" if lang else "kort lukar")}
            else:
                code, obj = 400, {"error": "handling manglar"}
            self._send(code, json.dumps(obj, ensure_ascii=False),
                       "application/json")
        elif self.path.startswith("/api/lang"):
            SPRAAK["val"] = "en" if ruv.get("lang") == "en" else "nn"
            self._send(200, json.dumps({"maal": SPRAAK["val"]}), "application/json")
        elif self.path.startswith("/api/preset"):
            code, obj = kall_preset(ruv.get("preset", ""))
            self._send(code, json.dumps(obj, ensure_ascii=False),
                       "application/json")
        elif self.path.startswith("/api/timelapse"):
            handling = self.path.rsplit("/", 1)[-1]
            code, obj = timelapse_api(handling, ruv)
            self._send(code, json.dumps(obj, ensure_ascii=False),
                       "application/json")
        elif self.path.startswith("/api/action/"):
            name = self.path.rsplit("/", 1)[-1]
            code, obj = utfor(name, ruv)
            self._send(code, json.dumps(tx_obj(obj), ensure_ascii=False),
                       "application/json")
        else:
            self._send(404, "nei")


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


if __name__ == "__main__":
    threading.Thread(target=heartbeat_loop, daemon=True).start()
    surv_conf_hent()
    os.makedirs(SURV_BILDE, exist_ok=True)
    port = int(os.environ.get("PORT", "8090"))
    logg(f"styringspanel startet på port {port}")
    Server(("0.0.0.0", port), Handler).serve_forever()
