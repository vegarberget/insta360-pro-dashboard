#!/usr/bin/env python3
# Røystekontroll for Insta360 Pro — PC-sida.
# Mikrofon og all tung tankeking her; kameraet får berre rene API-kall.
#
#   ./venv/bin/python voicewake.py            # PTT-tenar på :8095 (+ wake-valfritt)
#   GET /ptt?secs=8   → ta opp, transkriber, utfør kommando
#   GET /status       → hjartebank for dashbordet
#   --wake            = lytt òg etter "hei kamera" på PC-miken (eksperiment)
import argparse, json, os, re, subprocess, sys, threading, time
import urllib.request

KAMERA = os.environ.get("KAMERA", "http://10.101.164.177:8090")
PORT = 8095
MIK_SEK_DEFAULT = 8
whisper_modell = [None]
lås = threading.Lock()

KOMMANDOAR = [
    (r"\bburst\b", "burst", None),
    (r"\bstart(a)? opptak|\bta opp\b|\bstarte opptak\b", "rec_start", None),
    (r"stopp alt|stopp køen|\bstopp ko\b", "box_stop", None),
    (r"stopp opptak|\bstopp\b|\bavslutt", "rec_stop", None),
    (r"\bsy alt\b|\bstart syingen\b|\bsy ferdig\b|\bset(t)? i gang å sy\b", "box_stitch", None),
    (r"\bta (ett? |eitt |eit )?(bilete|bilde|foto)|\bbilde\b|\bbilete\b|\bfoto\b", "picture", None),
]


def last_whisper():
    if whisper_modell[0] is None:
        from faster_whisper import WhisperModel
        whisper_modell[0] = WhisperModel("small", device="cpu",
                                         compute_type="int8")
    return whisper_modell[0]


def ta_opp(seks):
    fil = "/tmp/voicewake.wav"
    subprocess.run(["arecord", "-q", "-d", str(int(seks)), "-r", "16000",
                    "-c", "1", "-t", "wav", fil], check=True)
    return fil


def transkribér(fil):
    import wave, numpy as np
    w = wave.open(fil, "rb")
    pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    audio = pcm.astype(np.float32) / 32768.0
    m = last_whisper()
    segs, _ = m.transcribe(audio, language="no", task="transcribe",
                           beam_size=1, vad_filter=True)
    return " ".join(s.text.strip() for s in segs).strip()


def post_api(sti, body=None):
    data = json.dumps(body or {}).encode()
    req = urllib.request.Request(KAMERA + sti, data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=45) as r:
        return json.loads(r.read().decode() or "{}")


def tolk(tekst):
    t = tekst.lower().replace("·", " ")
    t = re.sub(r"[^a-zæøåé ]", " ", t)
    for i, (mønster, handling, _) in enumerate(KOMMANDOAR):
        if re.search(mønster, t):
            # "sy" before generic stopp handled by ordering
            return handling, None
    if re.match(r"^(notat|dikter|lagre)", t):
        return "voice_note", re.sub(r"^(notat|dikter|lagre)( som| at)? ", "", t)
    return None, tekst


def utfør(tekst):
    handling, rest = tolk(tekst)
    if handling == "voice_note":
        r = post_api("/api/action/voice_note", {"text": rest or tekst})
        return "voice_note", r
    if handling:
        r = post_api("/api/action/" + handling)
        return handling, r
    return None, {"melding": "ingen kommando attkjend"}


def handler_factory():
    from http.server import BaseHTTPRequestHandler

    class H(BaseHTTPRequestHandler):
        def log_message(self, fmt, *a):
            print(time.strftime("%H:%M:%S"), self.path, flush=True)

        def _svør(self, kode, obj):
            data = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(kode)
            self.send_header("Content-Type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path.startswith("/status"):
                self._svør(200, {"ok": True, "whisper": whisper_modell[0] is not None})
                return
            if self.path.startswith("/ptt"):
                secs = MIK_SEK_DEFAULT
                try:
                    secs = int(self.path.split("secs=")[1].split("&")[0])
                except (IndexError, ValueError):
                    pass
                secs = max(2, min(20, secs))
                if not lås.acquire(blocking=False):
                    self._svør(409, {"error": "opptak frå før i gang"})
                    return
                try:
                    t0 = time.time()
                    fil = ta_opp(secs)
                    tekst = transkribér(fil)
                    handling, svar = utfør(tekst)
                    print("  %r -> %s (%.1f s)" % (tekst, handling, time.time() - t0),
                          flush=True)
                    self._svør(200, {"tekst": tekst, "kommando": handling,
                                     "svar": svar})
                except Exception as e:
                    self._svør(500, {"error": str(e)[:200]})
                finally:
                    lås.release()
                return
            self._svør(404, {"error": "nei"})

    return H


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--wake", action="store_true", help="ekperiment: oppvaking")
    a = ap.parse_args()
    if a.wake:
        threading.Thread(target=wake_loop, daemon=True).start()
    threading.Thread(target=last_whisper, daemon=True).start()  # varm opp
    from http.server import ThreadingHTTPServer
    print("røystetenar på :%d mot %s" % (PORT, KAMERA), flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), handler_factory()).serve_forever()


def wake_loop():
    """enkel vosk-vekjar: 'hei kamera' ~ 'hey camera' på PC-miken."""
    try:
        sys.path.insert(0, "/home/vegar/.hermes/cache/scratch")
        from vosk import Model, KaldiRecognizer, SetLogLevel
        SetLogLevel(-1)
        model = Model(os.path.expanduser("~/.local/share/vosk/vosk-en"))
        p = subprocess.Popen(["arecord", "-q", "-t", "raw", "-r", "16000",
                              "-c", "1", "-f", "S16_LE"],
                             stdout=subprocess.PIPE)
        r = KaldiRecognizer(model, 16000,
                            json.dumps(["hey", "hei", "camera", "kamera",
                                        "kamerat", "[unk]"]))
        while True:
            d = p.stdout.read(4000)
            if not d:
                break
            if r.AcceptWaveform(d):
                w = json.loads(r.Result()).get("text", "")
                if ("camera" in w or "kamera" in w) and \
                   ("hey" in w or "hei" in w or "kamerat" in w):
                    print("WEKKJA: %r" % w, flush=True)
                    with lås:
                        try:
                            fil = ta_opp(6)
                            tekst = transkribér(fil)
                            utfør(tekst)
                        except Exception as e:
                            print("wake-feil", e, flush=True)
    except Exception as e:
        print("wake-modus ute: %s" % e, flush=True)


if __name__ == "__main__":
    main()
