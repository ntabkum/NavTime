"""NavTime engine: the clock, the timecode, the network and the web API.

Nothing here draws anything. The UI (navtime_ui.py and the ui/ folder) talks to this file only
through the JSON API (/api/...) and the handful of functions named in navtime_ui's docstring.

    timecode maths and LTC encoder      frame_to_timecode, encode_smpte_frame, ...
    clock discipline                    FrameDiscipline (the zero-drift loop)
    time sources                        NTP / time server / manual, sync_external_clock
    server audio                        audio_generator_worker
    access token and sign-in            get_token, require_token, login
    network                             network_choices, Tailscale / ZeroTier detection
    web API                             the @app.route functions
    main(open_window)                   start-up banner and server
"""
import datetime
import hashlib
import hmac
import io
import ipaddress
import json
import math
import secrets
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from flask import Flask, Response, jsonify, redirect, request

import numpy as np
import ntplib
import requests

import navtime_https

import navtime_ui as ui   # the only thing the engine knows about the UI: see its docstring

try:
    import psutil  # optional: gives adapter names; falls back to sockets if missing
except ImportError:
    psutil = None

try:
    import segno  # optional: draws the QR code on the Connect tab
except ImportError:
    segno = None

try:
    import sounddevice as sd
except OSError as _e:
    sd = None
    print(f"WARNING: server audio library unavailable ({_e}). Browser audio still works.")

if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")

# Set by NavTime.py (the entry point) through configure(), so the version lives in one place.
APP_NAME = "NavTime"
APP_VERSION = "0.0.0"


def configure(app_name, app_version):
    global APP_NAME, APP_VERSION
    APP_NAME, APP_VERSION = app_name, app_version


app = Flask(__name__)

state = {
    "running": False,
    "time_source": "pc",
    "ntp_server": "pool.ntp.org",
    "ntp_max_stratum": 0,          # 0 = any, 1 = stratum 1 only, 2 = stratum 1 or 2
    "ntp_stratum": None,
    "ntp_note": "",
    "time_server_url": "",
    "fps": 29.97,
    "timezone": "local",
    "drop_frame": True,
    "manual_start": "00:00:00:00",
    "audio_device": "browser",
    "sample_rate": 48000,
    "offset_seconds": 0.0,
    "current_timecode": "00:00:00:00",
    "clock_offset": 0.0,
    "ntp_ok": True,
    "sync_delay_ms": 0.0,
    "phase_error_ms": 0.0,
    "slew_ppm": 0.0,
    "last_sync": 0.0,
    "manual_start_sod": 0.0,   # Manual Start Time as seconds into the day
    "manual_t0": 0.0,          # true time (epoch s) at which the timecode equals manual_start_sod
    "run_id": 0,               # counts Start presses, so devices that follow can tell a restart
    "host_config": None,       # the settings shared by the server's window and the devices that control it
    "config_rev": 0,           # counts changes to host_config, so every window can tell when to reload it
}

HOST_CONFIG_KEYS = ("time_source", "ntp_server", "ntp_max_stratum", "time_server_url", "fps",
                    "drop_frame", "manual_start", "timezone", "offset_seconds", "audio_device")

audio_thread = None
_ltc_level = 1.0
AMPLITUDE = 0.5


def get_tz(name):
    if not name or name == "local":
        return None
    try:
        hours = int(name)
    except (TypeError, ValueError):
        raise ValueError("Time zone must be Local or a whole number of hours from UTC-12 to UTC+12")
    if not -12 <= hours <= 12:
        raise ValueError("Time zone offset must be between UTC-12 and UTC+12")
    return datetime.timezone(datetime.timedelta(hours=hours))



def real_fps(fps):
    if abs(fps - 23.976) < 0.01:
        return 24000.0 / 1001.0
    if abs(fps - 29.97) < 0.01:
        return 30000.0 / 1001.0
    return float(fps)


def frame_to_timecode(n, nominal, drop):
    if drop:
        frames_per_day = 2589408
        n %= frames_per_day
        d, mm = divmod(n, 17982)
        n += 18 * d + (2 * ((mm - 2) // 1798) if mm >= 2 else 0)
    else:
        n %= nominal * 86400
    f = n % nominal
    s = (n // nominal) % 60
    m = (n // (nominal * 60)) % 60
    h = (n // (nominal * 3600)) % 24
    return h, m, s, f


def timecode_to_frame(text, nominal, drop):
    text = text.strip()
    if text.isdigit():  # typed without separators: 12000000 -> 12:00:00:00
        if len(text) > 8:
            raise ValueError("Start time must look like HH:MM:SS:FF")
        text = text.zfill(8)
        text = ":".join(text[i:i + 2] for i in range(0, 8, 2))
    parts = text.replace(";", ":").replace(".", ":").split(":")
    if len(parts) != 4:
        raise ValueError("Start time must look like HH:MM:SS:FF")
    try:
        h, m, s, f = (int(p) for p in parts)
    except ValueError:
        raise ValueError("Start time must look like HH:MM:SS:FF, using digits only")
    if not (0 <= h < 24 and 0 <= m < 60 and 0 <= s < 60 and 0 <= f < nominal):
        raise ValueError(f"Start time out of range for {nominal} frames/sec")
    if drop:
        if s == 0 and f < 2 and m % 10 != 0:
            raise ValueError(
                "Frames 00 and 01 do not exist at the start of this minute in drop-frame"
            )
        total_minutes = 60 * h + m
        return (h * 3600 + m * 60 + s) * 30 + f - 2 * (total_minutes - total_minutes // 10)
    return (h * 3600 + m * 60 + s) * nominal + f


def encode_smpte_frame(h, m, s, f, fps=30.0, sample_rate=48000,
                       drop_frame=False, samples_per_frame=None):
    global _ltc_level
    nominal = int(round(fps))
    if samples_per_frame is None:
        samples_per_frame = int(round(sample_rate / real_fps(fps)))

    bits = [0] * 80

    def put(start, count, value):
        for i in range(count):
            bits[start + i] = (value >> i) & 1

    put(0, 4, f % 10)
    put(8, 2, f // 10)
    bits[10] = 1 if drop_frame else 0
    put(16, 4, s % 10)
    put(24, 3, s // 10)
    put(32, 4, m % 10)
    put(40, 3, m // 10)
    put(48, 4, h % 10)
    put(56, 2, h // 10)
    bits[64:80] = [0, 0, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 0, 1]

    parity_pos = 59 if nominal == 25 else 27
    if bits.count(0) % 2 == 1:
        bits[parity_pos] = 1

    edges = (np.arange(81) * samples_per_frame) // 80
    out = np.empty(samples_per_frame, dtype=np.float32)
    level = _ltc_level
    for i, bit in enumerate(bits):
        start, end = int(edges[i]), int(edges[i + 1])
        n = end - start
        level = -level
        seg = np.full(n, level, dtype=np.float32)
        if bit == 1:
            seg[n // 2:] = -level
            level = -level
        out[start:end] = seg
    _ltc_level = level
    return out * AMPLITUDE


# ---------------------------------------------------------------------------
# Clock discipline
#
# A device that locks to LTC follows the *rate* of the signal, so frames must
# be strictly consecutive and evenly spaced. Frames are therefore counted
# (+1 each time), never re-derived from the clock. A slow control loop nudges
# the frame length by a few parts per million so the count stays glued to the
# (NTP-corrected) time of day. The sound card's crystal can be 50 ppm off
# (4 s/day) and the output still never repeats, skips or drifts.
# ---------------------------------------------------------------------------
JAM_THRESHOLD = 0.5     # s: a larger error re-jams the counter (start-up, clock step, DST)
MAX_SLEW = 300e-6       # largest rate correction: 300 ppm (< 1 sample per frame)
LOOP_KP = 0.01          # proportional gain, 1/s  (~100 s time constant)
LOOP_KI = 2e-5          # integral gain, 1/s^2    (learns the sound card's crystal error)
ERR_FILTER = 60         # frames (~2 s) of smoothing on the measured error, to ignore timing jitter


class FrameDiscipline:
    """Frame counter that follows the time of day without ever skipping a frame."""

    def __init__(self, rfps, sample_rate):
        self.rfps = rfps
        self.sample_rate = sample_rate
        self.day_frames = int(round(86400 * rfps))
        self.frame = None
        self.acc = 0.0
        self.integral = 0.0
        self.slew = 0.0       # fractional rate correction (+ = running behind, speed up)
        self.error = 0.0      # seconds, smoothed: time of day wanted minus time of day of the frame
        self.jams = 0

    @staticmethod
    def _wrap(x):
        return (x + 43200.0) % 86400.0 - 43200.0

    def next_frame(self, target_sod):
        """target_sod: time of day (s) at which the next frame will actually be heard."""
        if self.frame is not None:
            frame = self.frame + 1
            if frame >= self.day_frames:
                frame -= self.day_frames
            err = self._wrap(target_sod - frame / self.rfps)
        if self.frame is None or abs(err) > JAM_THRESHOLD:
            if self.frame is not None:
                self.jams += 1
            frame = int(round(target_sod * self.rfps)) % self.day_frames
            err = self._wrap(target_sod - frame / self.rfps)
            self.integral = 0.0
            self.slew = 0.0
            self.acc = 0.0
            self.error = err
        else:
            self.error += (err - self.error) / ERR_FILTER
            limit = MAX_SLEW / LOOP_KI
            self.integral = max(-limit, min(limit, self.integral + self.error / self.rfps))
            self.slew = max(-MAX_SLEW, min(MAX_SLEW, LOOP_KP * self.error + LOOP_KI * self.integral))
        self.frame = frame
        return frame

    def samples_for_frame(self):
        """Samples to write for this frame (varies by at most one sample, now and then)."""
        self.acc += self.sample_rate / self.rfps * (1.0 - self.slew)
        n = int(self.acc)
        self.acc -= n
        return n


NTP_SAMPLES = 4          # readings per sync; the one with the shortest round trip wins
SYNC_INTERVAL = 30.0     # seconds between background syncs while running
_offset_history = []
sync_thread = None


def record_clock_offset(offset, delay):
    """Keep the median of the last few syncs so one bad reading cannot move the clock."""
    _offset_history.append(offset)
    del _offset_history[:-5]
    state["clock_offset"] = sorted(_offset_history)[len(_offset_history) // 2]
    state["sync_delay_ms"] = round(delay * 1000.0, 1)
    state["ntp_ok"] = True
    state["last_sync"] = time.time()


def measure_time_source(source, ntp_server, max_stratum, url, quick=False):
    """Measure how far a time source is ahead of this PC's clock. Changes nothing.

    Returns {"sample": (offset, delay) or None, "ok": bool, "stratum": int or None, "note": str};
    a stratum of None after a failure means there is no new stratum to report."""
    result = {"sample": None, "ok": True, "stratum": None, "note": ""}
    if source == "ntp":
        client = ntplib.NTPClient()
        strict = max_stratum > 0
        best = None
        good = 0
        rejected = None          # stratum of the last reply that was turned away
        # A pool hands out a different server on each request, so when a stratum limit is set a few
        # extra requests are made to find servers that meet it.
        attempts = (1 if quick else NTP_SAMPLES) * (3 if strict else 1)
        want = 1 if quick else NTP_SAMPLES
        for i in range(attempts):
            try:
                r = client.request(ntp_server, version=3, timeout=1.5)
            except Exception:
                break
            if r.stratum < 1 or r.stratum > 15:        # 0 = server refused or not synchronised; 16 = unsynchronised
                rejected = r.stratum
            elif strict and r.stratum > max_stratum:
                rejected = r.stratum
            else:
                good += 1
                if best is None or r.delay < best.delay:
                    best = r
            if good >= want:
                break
            if not quick:
                time.sleep(0.15)
        if best is None:
            result["ok"] = False
            if rejected is not None and strict and 1 <= rejected <= 15:
                result["stratum"] = rejected
                limit = "stratum 1" if max_stratum == 1 else "stratum 1 or 2"
                result["note"] = f"{ntp_server} is stratum {rejected}, not {limit}"
            elif rejected is not None:
                result["note"] = f"{ntp_server} is not giving a usable time (stratum {rejected})"
            else:
                result["note"] = f"{ntp_server} could not be reached"
        else:
            result["stratum"] = best.stratum
            result["sample"] = (best.offset, best.delay)   # offset already corrects for network delay
    elif source == "server" and url:
        best = None
        for i in range(1 if quick else NTP_SAMPLES):
            try:
                t0 = time.time()
                data = requests.get(url, timeout=1.0).json()
                t1 = time.time()
                server_time = float(data.get("time", data.get("timestamp")))
            except Exception:
                break
            if best is None or t1 - t0 < best[1]:
                best = (server_time - (t0 + t1) / 2.0, t1 - t0)
            if i < NTP_SAMPLES - 1 and not quick:
                time.sleep(0.15)
        if best is None:
            result["ok"] = False
        else:
            result["sample"] = best
    return result


def sync_external_clock(quick=False):
    """Measure the generator's chosen time source and apply it to the generator's clock."""
    source = state["time_source"]
    if not (source == "ntp" or (source == "server" and state["time_server_url"])):
        _offset_history.clear()
        state["clock_offset"] = 0.0
        state["ntp_ok"] = True
        state["ntp_stratum"] = None
        state["ntp_note"] = ""
        return
    m = measure_time_source(source, state["ntp_server"], int(state["ntp_max_stratum"] or 0),
                            state["time_server_url"], quick)
    if m["stratum"] is not None:
        state["ntp_stratum"] = m["stratum"]
    if source == "ntp":
        state["ntp_note"] = m["note"]
    if m["sample"] is None:
        state["ntp_ok"] = False
    else:
        record_clock_offset(*m["sample"])


# ---- Time sources for devices that generate their own timecode ----
# A device set to "own settings" may use a different source from the generator here, so its
# source is measured separately and kept separately.
DEVICE_SOURCE_LIMIT = 32        # different sources remembered at once
_device_sources = {}
_device_lock = threading.Lock()


def _refresh_device_source(entry, key):
    m = measure_time_source(*key)
    if m["sample"] is not None:
        entry["history"] = (entry["history"] + [m["sample"][0]])[-5:]
        entry["offset"] = sorted(entry["history"])[len(entry["history"]) // 2]
    entry.update(ok=m["ok"], note=m["note"], when=time.time())
    if m["stratum"] is not None:
        entry["stratum"] = m["stratum"]


def device_time_source(source, ntp_server, max_stratum, url):
    """Offset and health of a device's time source. Only the first request waits for a
    measurement; later ones get the last value while it is renewed in the background."""
    if not (source == "ntp" or (source == "server" and url)):
        return {"offset": 0.0, "ok": True, "stratum": None, "note": ""}   # this PC's clock
    key = (source, ntp_server, max_stratum, url)
    with _device_lock:
        entry = _device_sources.get(key)
        if entry is None:
            if len(_device_sources) >= DEVICE_SOURCE_LIMIT:
                del _device_sources[min(_device_sources, key=lambda k: _device_sources[k]["when"])]
            entry = _device_sources[key] = {"offset": 0.0, "history": [], "ok": False, "stratum": None,
                                            "note": "", "when": 0.0, "lock": threading.Lock()}
    age = time.time() - entry["when"]
    stale = age >= (SYNC_INTERVAL if entry["ok"] else 5.0)
    if stale and entry["lock"].acquire(blocking=not entry["history"]):
        if entry["history"]:
            def renew():
                try:
                    _refresh_device_source(entry, key)
                finally:
                    entry["lock"].release()
            threading.Thread(target=renew, daemon=True).start()
        else:
            try:
                if time.time() - entry["when"] >= 5.0:
                    _refresh_device_source(entry, key)
            finally:
                entry["lock"].release()
    return entry


def clock_sync_loop():
    """Keeps the NTP offset fresh in every audio mode while the generator runs."""
    waited = 0.0
    while state["running"]:
        time.sleep(0.5)
        waited += 0.5
        if waited >= SYNC_INTERVAL:
            waited = 0.0
            sync_external_clock()


def audio_generator_worker():
    try:
        sample_rate = state["sample_rate"]
        fps = state["fps"]
        rfps = real_fps(fps)
        nominal = int(round(fps))
        drop = bool(state["drop_frame"]) and nominal == 30 and rfps != 30.0
        disc = FrameDiscipline(rfps, sample_rate)

        tz = get_tz(state["timezone"]) if state["time_source"] == "ntp" else None

        manual_start_sod = 0.0
        if state["time_source"] == "manual":
            start_frame = timecode_to_frame(state["manual_start"], nominal, drop)
            manual_start_sod = start_frame / rfps
            state["manual_start_sod"] = manual_start_sod

        device_val = state["audio_device"]
        device = None if device_val in ("", "default", None) else int(device_val)

        stream = sd.OutputStream(
            samplerate=sample_rate, channels=1, dtype="float32", device=device
        )
        stream.start()
        if state["time_source"] == "manual":
            # The first frame heard is the start time; other devices follow this timeline
            state["manual_t0"] = (time.time() + state["clock_offset"]
                                  + state["offset_seconds"] + stream.latency)

        while state["running"] and state["audio_device"] != "browser":
            now = time.time()
            heard_at = now + state["offset_seconds"] + stream.latency

            if state["time_source"] == "manual":
                target = (manual_start_sod
                          + (heard_at + state["clock_offset"] - state["manual_t0"])) % 86400.0
            else:
                dt = datetime.datetime.fromtimestamp(heard_at + state["clock_offset"], tz=tz)
                target = (
                    dt.hour * 3600 + dt.minute * 60 + dt.second
                    + dt.microsecond / 1_000_000.0
                )

            frame_no = disc.next_frame(target)
            h, m, s, f = frame_to_timecode(frame_no, nominal, drop)

            sep = ";" if drop else ":"
            state["current_timecode"] = f"{h:02d}:{m:02d}:{s:02d}{sep}{f:02d}"
            state["phase_error_ms"] = round(disc.error * 1000.0, 2)
            state["slew_ppm"] = round(disc.slew * 1e6, 1)

            frame_audio = encode_smpte_frame(
                h, m, s, f, fps=fps, sample_rate=sample_rate,
                drop_frame=drop, samples_per_frame=disc.samples_for_frame(),
            )
            stream.write(frame_audio)

        stream.stop()
        stream.close()
    except Exception as e:
        print(f"Audio Stream Error: {e}")
        state["running"] = False




SHUTDOWN_GRACE = 3.0  # seconds to wait for a reload before quitting
_shutdown_timer = None
_shutdown_lock = threading.Lock()


_LOOPBACK = ("127.0.0.1", "::1", "::ffff:127.0.0.1")
# A reverse proxy or tunnel running on this computer (Tailscale Serve or Funnel, Caddy, nginx,
# Cloudflare Tunnel) reaches NavTime from 127.0.0.1 on behalf of someone else. These headers
# give it away, so such a request is never trusted as "this computer".
_PROXY_HEADERS = ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "X-Real-IP",
                  "Forwarded", "CF-Connecting-IP", "Tailscale-User-Login")


def is_local_request():
    if request.remote_addr not in _LOOPBACK:
        return False
    return not any(h in request.headers for h in _PROXY_HEADERS)


def client_ip():
    """Address used to count failed sign-ins. Behind a proxy on this computer, the real
    client is the first X-Forwarded-For entry; from anywhere else the header is ignored."""
    if request.remote_addr in _LOOPBACK:
        fwd = request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
        if fwd:
            return fwd
    return request.remote_addr

# ---------------------------------------------------------------------------
# Access token for remote devices
# ---------------------------------------------------------------------------
# The computer running NavTime never needs it. Any other device must present the token:
# the QR code carries it, or the person types it on the login page. The token is 6 to 32
# letters and digits, kept in a small file in the user's settings folder.
TOKEN_RE = re.compile(r"^[A-Za-z0-9]{6,32}$")
TOKEN_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"
COOKIE_NAME = "navtime_auth"
_token_lock = threading.Lock()
_access_token = None
_login_fails = {}      # ip -> (count, locked_until)


def _config_dir():
    if sys.platform.startswith("win"):
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
    elif sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, APP_NAME)


def _token_path():
    return os.path.join(_config_dir(), "token.txt")


def _new_token(n=8):
    return "".join(secrets.choice(TOKEN_ALPHABET) for _ in range(n))


def _save_token(tok):
    try:
        os.makedirs(_config_dir(), exist_ok=True)
        with open(_token_path(), "w", encoding="utf-8") as f:
            f.write(tok)
        try:
            os.chmod(_token_path(), 0o600)
        except OSError:
            pass
    except OSError:
        pass   # the token still works for this run


def get_token():
    """The current access token: NAVA_TOKEN, else the saved one, else a new random one."""
    global _access_token
    with _token_lock:
        if _access_token is None:
            env = os.environ.get("NAVA_TOKEN", "")
            tok = env if TOKEN_RE.match(env) else None
            if env and not tok:
                print(" NAVA_TOKEN ignored: it must be 6 to 32 letters and digits.")
            if tok is None:
                try:
                    with open(_token_path(), encoding="utf-8") as f:
                        saved = f.read().strip()
                    tok = saved if TOKEN_RE.match(saved) else None
                except OSError:
                    tok = None
            if tok is None:
                tok = _new_token()
                _save_token(tok)
            _access_token = tok
        return _access_token


def set_token(tok):
    global _access_token
    with _token_lock:
        _access_token = tok
    _save_token(tok)


def _cookie_value():
    return hashlib.sha256(("navtime-session|" + get_token()).encode()).hexdigest()


def _cookie_name():
    # HTTPS gets its own cookie: a browser will not let plain HTTP overwrite a Secure one
    return COOKIE_NAME + "_s" if request.is_secure else COOKIE_NAME


def _has_valid_cookie():
    got = request.cookies.get(_cookie_name(), "")
    return hmac.compare_digest(got.encode(), _cookie_value().encode())


def _client_locked():
    n, until = _login_fails.get(client_ip(), (0, 0))
    return until > time.time()


def _token_ok(candidate):
    """Check a typed or scanned token, with a short lockout after repeated mistakes."""
    ip = client_ip()
    if _client_locked():
        return False
    if candidate and hmac.compare_digest(candidate.encode(), get_token().encode()):
        _login_fails.pop(ip, None)
        return True
    n, _ = _login_fails.get(ip, (0, 0))
    n += 1
    _login_fails[ip] = (n, time.time() + 60 if n >= 5 else 0)
    if n >= 5:
        _login_fails[ip] = (0, time.time() + 60)
    return False


def _grant(resp):
    resp.set_cookie(_cookie_name(), _cookie_value(), max_age=60 * 60 * 24 * 30,
                    httponly=True, samesite="Lax", secure=request.is_secure)
    return resp



def login_page(error=None, status=200):
    html = ui.render_login(APP_NAME, error)
    return Response(html, status=status, mimetype="text/html", headers={"Cache-Control": "no-store"})


@app.before_request
def require_token():
    """Other devices must sign in. The computer running NavTime is always trusted."""
    if is_local_request():
        return None
    path = request.path
    # /ca.crt is the public half of the certificate authority: a device needs it before it trusts us
    if path in ("/login", "/favicon.ico", "/ca.crt") or path.startswith("/assets/"):
        return None
    if _has_valid_cookie():
        return None
    # The QR code opens /?token=XXXXXX: accept it once, set the cookie and tidy the address.
    cand = request.args.get("token")
    if request.method == "GET" and path == "/" and cand is not None:
        if _token_ok(cand):
            return _grant(redirect("/"))
        return login_page("That token was not accepted." if not _client_locked()
                          else "Too many tries. Wait a minute and try again.", 401)
    if path.startswith("/api/"):
        return jsonify({"error": "Sign in required"}), 401
    return login_page(status=401)


@app.route("/login", methods=["GET", "POST"])
def login():
    if is_local_request():
        return redirect("/")
    if request.method == "POST":
        if _token_ok((request.form.get("token") or "").strip()):
            return _grant(redirect("/", code=303))
        return login_page("Too many tries. Wait a minute and try again." if _client_locked()
                          else "That token was not accepted.", 401)
    return login_page()


@app.route("/api/token", methods=["GET", "POST"])
def access_token():
    """Show or change the access token. Only the computer running NavTime may do this."""
    if not is_local_request():
        return jsonify({"error": "Only the computer running NavTime can change the token"}), 403
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        if data.get("generate"):
            set_token(_new_token())
        else:
            tok = str(data.get("token", "")).strip()
            if not TOKEN_RE.match(tok):
                return jsonify({"error": "The token must be 6 to 32 letters and digits, with no spaces or symbols."}), 400
            set_token(tok)
    return jsonify({"token": get_token()})


def cancel_shutdown():
    global _shutdown_timer
    with _shutdown_lock:
        if _shutdown_timer is not None:
            _shutdown_timer.cancel()
            _shutdown_timer = None


def hard_exit():
    """Stop audio, then terminate the whole process (closes every socket and thread)."""
    state["running"] = False
    time.sleep(0.3)  # let the audio thread close its stream
    print("UI window closed. Shutting down.")
    try:
        sys.stdout.flush()
    except Exception:
        pass
    os._exit(0)


@app.route("/")
def index():
    if is_local_request():
        cancel_shutdown()
    return ui.render_index(APP_NAME, APP_VERSION)


@app.route("/favicon.ico")
def favicon():
    return ui.send_asset("favicon.ico")


@app.route("/assets/<path:name>")
def assets(name):
    return ui.send_asset(name)


@app.route("/ui/<path:name>")
def ui_file(name):
    return ui.send_ui_file(name)


@app.route("/api/shutdown", methods=["POST"])
def shutdown_server():
    global _shutdown_timer
    if not is_local_request():
        return jsonify({"error": "Shutdown is only allowed from the server PC"}), 403
    with _shutdown_lock:
        if _shutdown_timer is not None:
            _shutdown_timer.cancel()
        _shutdown_timer = threading.Timer(SHUTDOWN_GRACE, hard_exit)
        _shutdown_timer.daemon = True
        _shutdown_timer.start()
    return jsonify({"ok": True})


@app.route("/api/devices")
def get_devices():
    if sd is None:
        return jsonify([])
    devices = sd.query_devices()
    output_devices = []
    for i, dev in enumerate(devices):
        if dev["max_output_channels"] > 0:
            output_devices.append({
                "id": i,
                "name": dev["name"],
                "hostapi": sd.query_hostapis(dev["hostapi"])["name"],
            })
    return jsonify(output_devices)


@app.route("/api/clock")
def get_clock():
    """Best estimate of true time (NTP-corrected). Browsers poll this to stay in step.

    Without arguments this is the generator's clock. A device with its own settings passes
    ?source=pc|ntp|server (with ntp_server, stratum, url) to get the time of its own source."""
    source = request.args.get("source")
    if source is None:
        offset, ok = state["clock_offset"], state["ntp_ok"]
        stratum, note = state["ntp_stratum"], state["ntp_note"]
    else:
        try:
            max_stratum = max(0, min(2, int(request.args.get("stratum", 0))))
        except ValueError:
            max_stratum = 0
        got = device_time_source(source, request.args.get("ntp_server", "").strip()[:253] or "pool.ntp.org",
                                 max_stratum, request.args.get("url", "")[:2000])
        offset, ok, stratum, note = got["offset"], got["ok"], got["stratum"], got["note"]
    return jsonify({
        "time": time.time() + offset,
        "ntp_ok": ok,
        "ntp_stratum": stratum,
        "ntp_note": note,
        "sync_delay_ms": state["sync_delay_ms"],
        "utc_offset_s": datetime.datetime.now().astimezone().utcoffset().total_seconds(),
    })


@app.route("/ca.crt")
def ca_certificate():
    """Install this on a device to remove its browser warning for NavTime's HTTPS address."""
    if https_server is None or https_server.custom is not None:
        return jsonify({"error": "There is no NavTime certificate to install"}), 404
    try:
        with open(https_server.ca_path, "rb") as f:
            data = f.read()
    except OSError:
        return jsonify({"error": "Certificate not found"}), 404
    return Response(data, mimetype="application/x-x509-ca-cert", headers={
        "Content-Disposition": "attachment; filename=NavTime-CA.crt", "Cache-Control": "no-store"})


@app.route("/api/network")
def network_info():
    """Adapters and URLs for the Connect tab."""
    if https_server is not None and is_local_request():
        https_server.refresh()     # a new network gets a certificate without a restart
    choices = network_choices()
    if https_server is not None:
        for c in choices:
            c["https_host"] = https_server.url_host(c["ip"])
    return jsonify({
        "https_custom": bool(https_server and https_server.custom),
        "port": SERVER_PORT,
        "https_port": https_server.port if https_server else None,
        "https_note": https_server.note if https_server else https_note,
        "local_only": all(c["loopback"] for c in choices),
        "qr_available": segno is not None,
        "choices": choices,
        "tailscale": tailscale_status(),
    })


@app.route("/api/qr")
def network_qr():
    """QR code (SVG) for the NavTime address on one of this computer's own adapters."""
    if segno is None:
        return jsonify({"error": "QR code library missing: the 'segno' folder must sit next to NavTime.py"}), 501
    ip = request.args.get("ip", "")
    if ip not in {c["ip"] for c in network_choices()}:
        return jsonify({"error": "Not an address of this computer"}), 404
    buf = io.BytesIO()
    base = f"http://{ip}:{SERVER_PORT}"
    if https_server is not None and request.args.get("scheme") == "https":
        base = f"https://{https_server.url_host(ip)}:{https_server.port}"
    segno.make(f"{base}/?token={get_token()}", error="m").save(
        buf, kind="svg", scale=8, border=3, dark="#000000", light="#ffffff", xmldecl=False)
    return Response(buf.getvalue(), mimetype="image/svg+xml",
                    headers={"Cache-Control": "no-store"})


@app.route("/api/version")
def get_version():
    return jsonify({"name": APP_NAME, "version": APP_VERSION})


_last_report = 0.0     # when a device last reported the timecode it is playing


def estimate_browser_timecode():
    """The timecode of a generator that is played in browsers, worked out from its timeline. Used while
    no device reports it (for example, when a remote device started it), so that the server's own
    window still shows the running timecode."""
    fps = state["fps"]
    rfps = real_fps(fps)
    nominal = int(round(fps))
    drop = bool(state["drop_frame"]) and nominal == 30 and rfps != 30.0
    now = time.time() + state["clock_offset"]
    if state["time_source"] == "manual":
        target = (state["manual_start_sod"] + (now - state["manual_t0"])) % 86400.0
    else:
        tz = get_tz(state["timezone"]) if state["time_source"] == "ntp" else None
        dt = datetime.datetime.fromtimestamp(now, tz=tz)
        target = dt.hour * 3600 + dt.minute * 60 + dt.second + dt.microsecond / 1_000_000.0
    h, m, sec, f = frame_to_timecode(int(target * rfps), nominal, drop)
    return f"{h:02d}:{m:02d}:{sec:02d}{';' if drop else ':'}{f:02d}"


@app.route("/api/status")
def get_status():
    if is_local_request():
        cancel_shutdown()  # a live local page (or a reload) keeps the server running
    if state["running"] and state["audio_device"] == "browser" and time.time() - _last_report > 1.5:
        state["current_timecode"] = estimate_browser_timecode()
    return jsonify(state)


@app.route("/api/start", methods=["POST"])
def start_generator():
    global audio_thread
    req_data = request.get_json(silent=True)
    if req_data is None:
        if request.get_data():
            return jsonify({"error": "The request body is not valid JSON"}), 400
        req_data = {}
    if not isinstance(req_data, dict):
        return jsonify({"error": "The request must be a JSON object"}), 400
    audio_device = req_data.get("audio_device", "default")

    restart = bool(req_data.get("restart"))   # Save and Apply while the generator is running
    if state["running"] and not restart:
        # Already running: pressing Start again changes nothing. Only Stop ends it.
        return jsonify({**state, "server_time": time.time()})

    if audio_device != "browser" and sd is None:
        return jsonify({
            "error": "Audio library (PortAudio) is not available on this server. Select 'This Device / Browser Audio' instead."
        }), 500

    # Check every value first. A bad request is refused with a clear message and changes nothing,
    # so it can never leave a running generator half reconfigured.
    def bad(msg):
        return jsonify({"error": msg}), 400

    time_source = req_data.get("time_source", "pc")
    if time_source not in ("pc", "ntp", "server", "manual"):
        return bad("Time Source must be Clock (Synced), NTP Server, Time Server or Manual Start Time")
    try:
        fps = float(req_data.get("fps", 30.0))
    except (TypeError, ValueError):
        return bad("Frame Rate must be a number")
    if not math.isfinite(fps) or not 1.0 <= fps <= 120.0:
        return bad("Frame Rate must be between 1 and 120")
    try:
        offset_seconds = float(req_data.get("offset_seconds", 0.0))
    except (TypeError, ValueError):
        return bad("Time Offset must be a number of seconds")
    if not math.isfinite(offset_seconds) or abs(offset_seconds) > 86400:
        return bad("Time Offset must be within one day (86400 seconds)")
    try:
        ntp_max_stratum = max(0, min(2, int(req_data.get("ntp_max_stratum", 0))))
    except (TypeError, ValueError):
        ntp_max_stratum = 0
    if audio_device not in ("browser", "", "default", None):
        try:
            int(audio_device)
        except (TypeError, ValueError):
            return bad("Audio Output Device is not recognised. Choose one from the list.")
    drop_frame = bool(req_data.get("drop_frame", False))
    manual_start = str(req_data.get("manual_start", "00:00:00:00"))
    timezone = str(req_data.get("timezone", "local"))

    if time_source == "ntp":
        try:
            get_tz(timezone)
        except ValueError as e:
            return bad(str(e))

    start_frame = None
    if time_source == "manual":
        nominal = int(round(fps))
        drop = drop_frame and abs(fps - 29.97) < 0.01
        try:
            start_frame = timecode_to_frame(manual_start, nominal, drop)
        except (ValueError, ZeroDivisionError) as e:
            return bad(str(e) or "Start Time must look like HH:MM:SS:FF")

    # Everything is valid: apply it
    state["time_source"] = time_source
    state["ntp_server"] = (str(req_data.get("ntp_server") or "").strip() or "pool.ntp.org")
    state["ntp_max_stratum"] = ntp_max_stratum
    state["time_server_url"] = str(req_data.get("time_server_url") or "")
    state["fps"] = fps
    state["drop_frame"] = drop_frame
    state["manual_start"] = manual_start
    state["timezone"] = timezone
    state["audio_device"] = audio_device
    state["offset_seconds"] = offset_seconds

    if start_frame is not None:
        state["manual_start_sod"] = start_frame / real_fps(fps)
        h, m, sec, fr = frame_to_timecode(start_frame, nominal, drop)
        # The display shows the start time from the moment Start is pressed
        state["current_timecode"] = f"{h:02d}:{m:02d}:{sec:02d}{';' if drop else ':'}{fr:02d}"

    if restart and state["running"]:
        # Stop the running audio thread, then start again with the new settings
        state["running"] = False
        if audio_thread is not None and audio_thread.is_alive():
            audio_thread.join(timeout=3.0)

    # A quick Stop then Start (two devices can press them) must not leave the old output playing
    if not state["running"] and audio_thread is not None and audio_thread.is_alive():
        audio_thread.join(timeout=3.0)

    _offset_history.clear()
    sync_external_clock()
    if state["time_source"] == "ntp" and state["ntp_max_stratum"] and not state["ntp_ok"]:
        # With a stratum limit set, NavTime never falls back to a server of a higher stratum
        return jsonify({"error": (state["ntp_note"] or "The NTP server gave no reply within the stratum limit")
                        + ". Choose another server, or set NTP Stratum to Any."}), 400
    state["manual_t0"] = time.time() + state["clock_offset"]
    state["run_id"] += 1
    state["running"] = True

    global sync_thread
    if sync_thread is None or not sync_thread.is_alive():
        sync_thread = threading.Thread(target=clock_sync_loop, daemon=True)
        sync_thread.start()

    if audio_device != "browser":
        audio_thread = threading.Thread(target=audio_generator_worker, daemon=True)
        audio_thread.start()

    return jsonify({**state, "server_time": time.time()})


@app.route("/api/config", methods=["POST"])
def set_host_config():
    """The timecode settings shared by the server's window and the devices that follow and control it."""
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "The request must be a JSON object"}), 400
    shared = {}
    for key in HOST_CONFIG_KEYS:
        if key not in body:
            continue
        value = body[key]
        ok = (isinstance(value, str) and len(value) <= 200) or isinstance(value, bool) or (
            isinstance(value, (int, float)) and math.isfinite(value))
        if not ok:
            return jsonify({"error": f"Invalid value for {key}"}), 400
        shared[key] = value
    state["host_config"] = shared
    state["config_rev"] += 1
    return jsonify({"ok": True, "rev": state["config_rev"]})


@app.route("/api/anchor", methods=["POST"])
def set_anchor():
    """A phone or tablet that starts Manual Start Time reports the true time at which its
    first frame is heard, so devices that follow the server count from the same moment."""
    body = request.get_json(silent=True)
    t0 = body.get("t0") if isinstance(body, dict) else None
    try:
        t0 = float(t0)
    except (TypeError, ValueError):
        return jsonify({"error": "t0 must be a number"}), 400
    if not math.isfinite(t0):
        return jsonify({"error": "t0 must be a number"}), 400
    now = time.time() + state["clock_offset"]
    if not state["running"] or state["time_source"] != "manual" or abs(t0 - now) > 10.0:
        return jsonify({"error": "Not accepted"}), 409
    state["manual_t0"] = t0
    return jsonify({"ok": True})


TIMECODE_RE = re.compile(r"^\d\d:\d\d:\d\d[:;]\d\d$")


@app.route("/api/stop", methods=["POST"])
def stop_generator():
    state["running"] = False
    # A device that was playing the timecode reports where it stopped, so the display stays there
    tc = str((request.get_json(silent=True) or {}).get("timecode", ""))
    if TIMECODE_RE.match(tc):
        state["current_timecode"] = tc
    return jsonify(state)


@app.route("/api/report", methods=["POST"])
def report_timecode():
    """The device playing the timecode in its browser reports it, so the server's own record
    (shown by devices that are not playing, and held after Stop) stays current."""
    global _last_report
    tc = str((request.get_json(silent=True) or {}).get("timecode", ""))
    if state["running"] and state["audio_device"] == "browser" and TIMECODE_RE.match(tc):
        state["current_timecode"] = tc
        _last_report = time.time()
    return jsonify({"ok": True})


@app.route("/api/timecode", methods=["POST"])
def set_timecode():
    """Sets the timecode shown while stopped (the Reset button, and Save and Apply)."""
    tc = str((request.get_json(silent=True) or {}).get("timecode", ""))
    if state["running"]:
        return jsonify({"error": "The generator is running"}), 409
    if not TIMECODE_RE.match(tc):
        return jsonify({"error": "Timecode must look like HH:MM:SS:FF"}), 400
    state["current_timecode"] = tc
    return jsonify({"ok": True})


def port_is_free(host, port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        # Just after a restart, closed connections must not make the port look busy: a router
        # forwards to a fixed port. (On Windows this option would hide a real listener.)
        if os.name != "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
            return True
        except OSError:
            return False


def find_free_port(host, preferred, tries=20):
    for port in range(preferred, preferred + tries):
        if port_is_free(host, port):
            return port
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return sock.getsockname()[1]


def get_lan_ip():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("10.255.255.255", 1))
            return sock.getsockname()[0]
    except OSError:
        return None


def get_bind_addresses(host):
    """Returns [(interface_name, ipv4_address), ...] the server is reachable on.

    A specific host binds only that address. '0.0.0.0' binds every IPv4
    interface on this computer, so all of them are listed.
    """
    if host not in ("0.0.0.0", ""):
        return [("", host)]

    found = []

    def add(name, ip):
        if ip and not any(ip == existing for _, existing in found):
            found.append((name, ip))

    if psutil is not None:
        try:
            for name, addrs in psutil.net_if_addrs().items():
                for a in addrs:
                    if a.family == socket.AF_INET:
                        add(name, a.address)
        except Exception:
            pass

    if not found:  # fallback without psutil: no adapter names
        try:
            for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
                add("", ip)
        except OSError:
            pass
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                add("", info[4][0])
        except OSError:
            pass
        add("", get_lan_ip())
        add("Loopback", "127.0.0.1")

    # Loopback last, everything else in discovery order
    found.sort(key=lambda item: item[1].startswith("127."))
    return found


# ---------------------------------------------------------------------------
# Tailscale: reach NavTime from anywhere through the person's own private network
# ---------------------------------------------------------------------------
# Tailscale gives each device a private address in 100.64.0.0/10 and encrypts the traffic
# between devices, so no router port needs opening. NavTime only has to listen on that adapter,
# which it already does. This section finds the adapter, asks the Tailscale program (if it is
# installed) for its name and sign-in state, and shows both in the Connect tab.
TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")
_ts_cache = {"at": 0.0, "info": None}


def is_tailscale_ip(ip):
    try:
        return ipaddress.ip_address(ip) in TAILSCALE_NET
    except ValueError:
        return False


def _tailscale_cli():
    found = shutil.which("tailscale")
    if found:
        return found
    for path in (r"C:\Program Files\Tailscale\tailscale.exe",
                 r"C:\Program Files (x86)\Tailscale\tailscale.exe",
                 "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
                 "/usr/local/bin/tailscale", "/usr/bin/tailscale"):
        if os.path.isfile(path):
            return path
    return None


def tailscale_status():
    """{'installed', 'running', 'name', 'ip'} from `tailscale status --json`, cached for 20 s.
    Every failure just means 'unknown': the adapter list still works without it."""
    now = time.time()
    if _ts_cache["info"] is not None and now - _ts_cache["at"] < 20:
        return _ts_cache["info"]
    info = {"installed": False, "running": False, "name": "", "ip": ""}
    cli = _tailscale_cli()
    if cli:
        info["installed"] = True
        try:
            kw = {"creationflags": 0x08000000} if sys.platform == "win32" else {}   # no console window
            out = subprocess.run([cli, "status", "--json"], capture_output=True, text=True,
                                 timeout=3, **kw)
            data = json.loads(out.stdout or "{}")
            me = data.get("Self") or {}
            ips = [i for i in (me.get("TailscaleIPs") or data.get("TailscaleIPs") or []) if is_tailscale_ip(i)]
            info["running"] = data.get("BackendState") == "Running" and bool(ips)
            if info["running"]:
                info["ip"] = ips[0]
                info["name"] = (me.get("DNSName") or "").rstrip(".")
        except Exception:
            pass
    _ts_cache.update(at=now, info=info)
    return info


# Address the server is bound to and the port it ended up on (set in __main__)
BIND_HOST = "0.0.0.0"
SERVER_PORT = 5050
https_server = None    # the HTTPS listener, once running
https_note = ""        # why HTTPS is not running, shown on the Connect tab


def _certificate_addresses():
    choices = network_choices()
    return ([c["ip"] for c in choices], [c["dns_name"] for c in choices if c["dns_name"]])


def start_https(host, http_port):
    """Serve the same app over HTTPS on a second port. A failure never stops plain HTTP."""
    global https_server, https_note
    if os.environ.get("NAVA_HTTPS") == "0":
        https_note = "HTTPS is turned off (NAVA_HTTPS=0)."
        return
    if navtime_https.MISSING:
        https_note = "HTTPS needs two more Python packages: run pip install -r requirements.txt"
        return
    try:
        wanted = int(os.environ.get("NAVA_HTTPS_PORT", "5443"))
    except ValueError:
        wanted = 5443
    try:
        port = find_free_port(host, wanted)
        if port == http_port:
            port = find_free_port(host, port + 1)
        server = navtime_https.HttpsServer(app, host, port, _config_dir(), _certificate_addresses)
        server.start()
    except Exception as exc:     # certificate folder not writable, port refused, and so on
        https_note = f"HTTPS could not start: {exc}"
        return
    https_server = server
    https_note = server.note


def network_choices():
    """Addresses other devices can use to reach NavTime, one per network adapter.

    The adapter that carries the default route comes first and is flagged
    "default"; link-local (169.254.x.x) addresses go last. Loopback is only
    listed when nothing else exists, since a phone cannot use it.
    """
    up = {}
    if psutil is not None:
        try:
            up = {name: st.isup for name, st in psutil.net_if_stats().items()}
        except Exception:
            up = {}
    default_ip = get_lan_ip()
    ts = tailscale_status()
    choices = []
    for name, ip in get_bind_addresses(BIND_HOST):
        if up and name and up.get(name) is False:
            continue  # adapter is down or unplugged
        lname = name.lower()
        is_ts = is_tailscale_ip(ip) or "tailscale" in lname
        vpn = "Tailscale" if is_ts else ("ZeroTier" if ("zerotier" in lname or re.match(r"^zt", lname)) else "")
        choices.append({
            "name": name,
            "ip": ip,
            "url": f"http://{ip}:{SERVER_PORT}",
            "default": ip == default_ip and not vpn,
            "loopback": ip.startswith("127."),
            "linklocal": ip.startswith("169.254."),
            "tailscale": is_ts,
            "vpn": vpn,
            "dns_name": ts["name"] if is_ts and ts["ip"] == ip else "",
        })
    if (ts["running"] and BIND_HOST in ("0.0.0.0", "")
            and not any(c["ip"] == ts["ip"] for c in choices)):
        # Tailscale is up but the adapter was not listed (for example without psutil)
        choices.append({"name": "Tailscale", "ip": ts["ip"], "url": f"http://{ts['ip']}:{SERVER_PORT}",
                        "default": False, "loopback": False, "linklocal": False,
                        "tailscale": True, "vpn": "Tailscale", "dns_name": ts["name"]})
    usable = [c for c in choices if not c["loopback"]]
    if usable:
        choices = usable
    choices.sort(key=lambda c: (not c["default"], c["linklocal"], c["loopback"], not c["vpn"]))
    if choices and not any(c["default"] for c in choices):
        choices[0]["default"] = True   # for example a computer that only has Tailscale
    return choices




def main(open_window=None):
    """Choose a port, print the start-up banner and serve until the process ends.

    open_window(port, url), if given, is called on a background thread once the server is up;
    NavTime.py passes the UI's window opener. NAVA_NO_BROWSER=1 turns it off."""
    global BIND_HOST, SERVER_PORT
    host = os.environ.get("NAVA_HOST", "0.0.0.0")
    try:
        preferred_port = int(os.environ.get("NAVA_PORT", "5050"))
    except ValueError:
        preferred_port = 5050

    port = find_free_port(host, preferred_port)
    url = f"http://127.0.0.1:{port}"
    BIND_HOST, SERVER_PORT = host, port
    start_https(host, port)

    print("=" * 56)
    print(f" {APP_NAME} {APP_VERSION}")
    if port != preferred_port:
        print(f" Port {preferred_port} is in use, using port {port} instead.")
    addresses = get_bind_addresses(host)
    if host in ("0.0.0.0", ""):
        print(f" Listening on ALL network interfaces, port {port}:")
    else:
        print(f" Listening on {host}, port {port}:")
    width = max((len(name) for name, _ in addresses), default=0)
    for name, ip in addresses:
        label = f"{name:<{width}}  " if width else ""
        print(f"   {label}http://{ip}:{port}")
    if host in ("0.0.0.0", ""):
        print(" Other devices on the same network can use any non-127 address above.")
    for c in network_choices():
        if c["tailscale"]:
            print(f"\n Tailscale (remote access from anywhere): {c['url']}"
                  + (f"  or  http://{c['dns_name']}:{port}" if c["dns_name"] else ""))
            break
    if segno is not None and sys.stdout.isatty():
        try:
            best = next((c for c in network_choices() if c["default"]), None)
            if best and not best["loopback"]:
                url_for_phone = (f"https://{https_server.url_host(best['ip'])}:{https_server.port}"
                                 if https_server else best["url"])
                print(f"\n Scan with a phone camera to open {url_for_phone}\n")
                segno.make(f"{url_for_phone}/?token={get_token()}", error="m").terminal(compact=True, border=2)
                print()
        except Exception:
            pass
    if https_server:
        print(f"\n HTTPS (best for phones and other computers): port {https_server.port}")
        for host_shown in dict.fromkeys(https_server.url_host(ip) for _, ip in addresses):
            print(f"   https://{host_shown}:{https_server.port}")
        if https_server.note:
            print(f" {https_server.note}")
        if https_server.custom:
            print(" Using your own certificate.")
        else:
            print(" A browser warns once until NavTime's certificate (/ca.crt) is installed on it.")
    else:
        print(f" {https_note}")
    print(f" Access token for other devices: {get_token()}")
    print(" Close this window (or press Ctrl+C) to quit.")
    print("=" * 56)

    if open_window is not None and os.environ.get("NAVA_NO_BROWSER") != "1":
        threading.Thread(
            target=open_window, args=(port, url), daemon=True
        ).start()

    try:
        try:
            from waitress import serve
        except ImportError:
            print("Waitress is not installed; using Flask's development server.")
            app.run(host=host, port=port, debug=False)
        else:
            # Keep the X-Forwarded-* headers: waitress would delete them, and they are how NavTime
            # tells a proxy or tunnel on this computer apart from the local window (is_local_request).
            try:
                serve(app, host=host, port=port, threads=4, clear_untrusted_proxy_headers=False)
            except ValueError:   # a waitress version that does not know the option
                serve(app, host=host, port=port, threads=4)
    finally:
        if https_server is not None:
            https_server.stop()
