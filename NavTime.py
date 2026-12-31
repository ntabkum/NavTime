import datetime
import hashlib
import hmac
import io
import ipaddress
import json
import secrets
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from flask import Flask, Response, jsonify, make_response, redirect, render_template_string, request, send_from_directory
import numpy as np
import ntplib
import requests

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

APP_NAME = "NavTime"
APP_VERSION = "1.1.0"


def resource_path(*parts):
    """Folder of bundled files: next to this script, or inside the PyInstaller bundle."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, *parts)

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
}

audio_thread = None
_ltc_level = 1.0
AMPLITUDE = 0.5


def get_tz(name):
    if not name or name == "local":
        return None
    hours = int(name)
    if not -12 <= hours <= 12:
        raise ValueError("Time zone offset must be between UTC-12 and UTC+12")
    return datetime.timezone(datetime.timedelta(hours=hours))


TZ_OPTIONS = '<option value="local">Local (Server PC\'s time zone)</option>' + "".join(
    f'<option value="{h}">{"UTC" if h == 0 else f"UTC{h:+d}"}</option>'
    for h in range(12, -13, -1)
)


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
    h, m, s, f = (int(p) for p in parts)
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


def sync_external_clock(quick=False):
    """Measure how far the chosen time source is ahead of this PC's clock."""
    source = state["time_source"]
    if source == "ntp":
        client = ntplib.NTPClient()
        max_stratum = int(state["ntp_max_stratum"] or 0)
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
                r = client.request(state["ntp_server"], version=3, timeout=1.5)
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
            state["ntp_ok"] = False
            if rejected is not None and strict and 1 <= rejected <= 15:
                state["ntp_stratum"] = rejected
                limit = "stratum 1" if max_stratum == 1 else "stratum 1 or 2"
                state["ntp_note"] = f"{state['ntp_server']} is stratum {rejected}, not {limit}"
            elif rejected is not None:
                state["ntp_note"] = f"{state['ntp_server']} is not giving a usable time (stratum {rejected})"
            else:
                state["ntp_note"] = f"{state['ntp_server']} could not be reached"
        else:
            state["ntp_stratum"] = best.stratum
            state["ntp_note"] = ""
            record_clock_offset(best.offset, best.delay)  # offset already corrects for network delay
    elif source == "server" and state["time_server_url"]:
        best = None
        for i in range(1 if quick else NTP_SAMPLES):
            try:
                t0 = time.time()
                data = requests.get(state["time_server_url"], timeout=1.0).json()
                t1 = time.time()
                server_time = float(data.get("time", data.get("timestamp")))
            except Exception:
                break
            if best is None or t1 - t0 < best[1]:
                best = (server_time - (t0 + t1) / 2.0, t1 - t0)
            if i < NTP_SAMPLES - 1 and not quick:
                time.sleep(0.15)
        if best is None:
            state["ntp_ok"] = False
        else:
            record_clock_offset(*best)
    else:
        _offset_history.clear()
        state["clock_offset"] = 0.0
        state["ntp_ok"] = True
        state["ntp_stratum"] = None
        state["ntp_note"] = ""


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


HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
    <meta name="apple-mobile-web-app-capable" content="yes">
    <meta name="theme-color" content="#0f172a">
    <title>{{ app_name }}</title>
    <link rel="icon" href="/favicon.ico" sizes="any">
    <link rel="icon" type="image/svg+xml" href="/assets/favicon.svg">
    <link rel="icon" type="image/png" sizes="32x32" href="/assets/favicon-32.png">
    <link rel="icon" type="image/png" sizes="16x16" href="/assets/favicon-16.png">
    <link rel="apple-touch-icon" href="/assets/apple-touch-icon.png">
    <link rel="manifest" href="/assets/site.webmanifest">
    <style>
        /* Theme colours are CSS variables. These are the Midnight defaults; the
           script in <head> overwrites them from the saved theme before first paint. */
        :root {
            --bg: #0f172a; --card: #1e293b; --card-border: transparent; --text: #f8fafc; --muted: #cbd5e1;
            --accent: #38bdf8; --input-bg: #0f172a; --border: #475569;
            --disp-bg: #020617; --disp-border: #334155; --disp-text: #4ade80;
            --go: #22c55e; --go-hover: #16a34a; --stop: #ef4444; --stop-hover: #dc2626;
            --btn-text: #ffffff; --shadow: rgba(0,0,0,0.5);
            --disp-glow: transparent; --logo-on: #facc15;
        }

        /* Everything is sized in rem. fitToWindow() sets the root size so the whole
           interface fits the window; this value is only the starting point. */
        html { -webkit-text-size-adjust: 100%; font-size: 16px; }
        *, *::before, *::after { box-sizing: border-box; }
        [hidden] { display: none !important; }
        :focus-visible { outline: 0.15rem solid var(--accent); outline-offset: 0.1rem; }
        body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: var(--bg); color: var(--text); margin: 0;
               padding: max(0.6rem, env(safe-area-inset-top)) max(0.6rem, env(safe-area-inset-right)) max(0.6rem, env(safe-area-inset-bottom)) max(0.6rem, env(safe-area-inset-left));
               display: flex; min-height: 100vh; min-height: 100dvh; }
        /* margin:auto centres the card, and still allows scrolling if the window is tiny */
        .container { width: 100%; max-width: 44rem; margin: auto; background: var(--card); border: 1px solid var(--card-border); padding: 1.25rem; border-radius: 0.75rem; box-shadow: 0 0.6rem 1.6rem var(--shadow); }
        .stage { container-type: inline-size; min-width: 0; }
        .controls { min-width: 0; }
        /* Wide windows: timecode on the left, controls on the right */
        .container.wide-layout { max-width: 76rem; display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 1.5rem; align-items: center; }
        .wide-layout .tc-display { margin-bottom: 0; }
        .lockinfo { min-height: 1.3em; text-align: center; font-size: 0.85rem; color: var(--muted); margin: -0.9rem 0 1.2rem; font-variant-numeric: tabular-nums; }
        .wide-layout .lockinfo { margin: 0.7rem 0 0; }
        h1 .ver { font-size: 0.75rem; font-weight: 600; color: var(--muted, #8a93a6); border: 1px solid currentColor; border-radius: 999px; padding: 0.1rem 0.55rem; align-self: flex-end; margin-bottom: 0.25rem; opacity: 0.8; }
        h1 { font-size: 1.6rem; margin: 0 0 1.2rem; color: var(--accent); text-align: center; display: flex; align-items: center; justify-content: center; gap: 0.7rem; }
        .logo { width: 2.8rem; height: 2.8rem; flex: none; }
        /* Logo animates only while the generator is running */
        .logo .wave { transform: translateX(-36px); }
        .logo .blip { opacity: 1; }
        .logo.logo-on { background: var(--logo-on); }
        .logo.logo-on .wave { animation: logoScroll 1s linear infinite; }
        .logo.logo-on .blip { animation: logoBlip 1s steps(1) infinite; }
        @keyframes logoScroll { from { transform: translateX(0); } to { transform: translateX(-36px); } }
        @keyframes logoBlip { 0% { opacity: 1; } 50% { opacity: 0.15; } }
        .tc-display { background: var(--disp-bg); border: 0.12rem solid var(--disp-border); font-family: ui-monospace, Menlo, Consolas, monospace;
                      font-size: 2.4rem; white-space: nowrap; overflow: hidden; text-align: center; padding: 0.4em 0.2em;
                      border-radius: 0.5rem; color: var(--disp-text); letter-spacing: 0.02em; margin-bottom: 1.5rem; box-shadow: inset 0 0.12rem 0.4rem rgba(0,0,0,0.8); text-shadow: 0 0 0.7rem var(--disp-glow); }
        /* Timecode fills the card width and grows/shrinks with it */
        @supports (font-size: 1cqw) {
            .tc-display { font-size: 12.5cqw; }
        }
        .status-badge { display: inline-block; padding: 0.3rem 0.7rem; border-radius: 0.3rem; font-size: 0.85rem; font-weight: bold; text-transform: uppercase; margin-bottom: 1.2rem; color: var(--btn-text); }
        .stopped { background: var(--stop); }
        .running { background: var(--go); }

        /* Tabs */
        .tabs { display: flex; gap: 0.25rem; margin-bottom: 1.25rem; border-bottom: 1px solid var(--border); }
        label { display: block; font-size: 0.9rem; margin-bottom: 0.35rem; color: var(--muted); }
        select, input { width: 100%; min-width: 0; min-height: 2.75rem; padding: 0.6rem 0.75rem; font-size: 1rem; background: var(--input-bg); border: 1px solid var(--border); color: var(--text); border-radius: 0.4rem; -webkit-appearance: none; appearance: none; }
        /* Phones/tablets zoom into inputs smaller than 16px */
        @media (pointer: coarse) { select, input { font-size: max(16px, 1rem); } }
        select { text-overflow: ellipsis; background-image: linear-gradient(45deg, transparent 50%, var(--muted) 50%), linear-gradient(135deg, var(--muted) 50%, transparent 50%); background-position: calc(100% - 1.1rem) 50%, calc(100% - 0.8rem) 50%; background-size: 0.3rem 0.3rem, 0.3rem 0.3rem; background-repeat: no-repeat; padding-right: 2.2rem; }
        button:disabled { opacity: 0.4; cursor: not-allowed; }
        button { touch-action: manipulation; -webkit-tap-highlight-color: transparent; }
        button { flex: 1; min-height: 3rem; padding: 0.75rem; font-size: 1rem; font-weight: bold; border: none; border-radius: 0.4rem; cursor: pointer; transition: background 0.2s, color 0.2s; }
        .tab { min-height: 2.6rem; padding: 0.5rem 0.75rem; background: transparent; color: var(--muted); border-bottom: 0.2rem solid transparent; border-radius: 0.4rem 0.4rem 0 0; font-weight: 600; margin-bottom: -1px; }
        .tab:hover { color: var(--text); }
        .tab[aria-selected="true"] { color: var(--accent); border-bottom-color: var(--accent); }

        /* Generator form: fields flow into as many columns as fit */
        #configForm, .settings-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 15rem), 1fr)); gap: 1rem 1.25rem; align-items: start; }
        .form-group { margin: 0; min-width: 0; }
        .form-group.wide { grid-column: 1 / -1; }
        .actions { grid-column: 1 / -1; display: flex; gap: 0.75rem; margin-top: 0.75rem; }
        #startBtn { background: var(--go); color: var(--btn-text); }
        #startBtn:hover { background: var(--go-hover); }
        #stopBtn { background: var(--stop); color: var(--btn-text); }
        #stopBtn:hover { background: var(--stop-hover); }
        .conditional { display: none; }

        /* Settings panel */
        #panelSettings { display: grid; gap: 1.6rem; }
        .seg { display: flex; gap: 0.5rem; }
        .seg-btn { min-height: 2.75rem; background: var(--input-bg); color: var(--text); border: 1px solid var(--border); font-weight: 600; }
        .seg-btn:hover { border-color: var(--accent); }
        .seg-btn[aria-pressed="true"] { background: var(--accent); color: var(--bg); border-color: var(--accent); }
        .theme-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 8rem), 1fr)); gap: 0.75rem; }
        .theme-card { display: flex; flex-direction: column; align-items: flex-start; gap: 0.6rem; min-height: 4.5rem; padding: 0.75rem; border: 1px solid rgba(128,128,128,0.55); text-align: left; font-weight: 600; }
        .theme-card .chips { display: flex; gap: 0.3rem; }
        .theme-card .chips i { display: block; width: 1rem; height: 1rem; border-radius: 50%; border: 1px solid rgba(128,128,128,0.55); }
        .theme-card[aria-pressed="true"] { outline: 0.18rem solid var(--accent); outline-offset: 0.15rem; }
        .theme-card .chips { width: 100%; align-items: center; }
        .theme-card[aria-pressed="true"] .chips::after { content: "✓"; margin-left: auto; font-size: 0.95rem; }
        .settings-footer { display: flex; flex-wrap: wrap; gap: 0.75rem; justify-content: space-between; }
        .settings-stack { display: grid; gap: 1.2rem; }
        #panelSettings h2 { font-size: 1rem; margin: 0 0 0.9rem; padding-bottom: 0.4rem; color: var(--accent); border-bottom: 1px solid var(--border); }
        .primary-btn { flex: 1 1 12rem; background: var(--accent); color: var(--bg); }
        .primary-btn:hover { filter: brightness(1.12); }
        .summary { min-height: 1.4em; grid-column: 1 / -1; text-align: center; font-size: 0.95rem; color: var(--muted); }
        .note { grid-column: 1 / -1; padding: 0.6rem 0.8rem; border: 1px solid var(--accent); border-radius: 0.4rem; font-size: 0.9rem; color: var(--text); }
        .ghost-btn { flex: none; min-height: 2.5rem; background: transparent; color: var(--text); border: 1px solid var(--border); font-weight: 600; }
        .ghost-btn:hover { border-color: var(--accent); }

        /* Connect tab */
        #panelConnect { display: grid; gap: 1rem; justify-items: center; }
        #panelConnect .form-group { width: 100%; }
        #token_input { flex: 1; min-width: 0; }
        .qr-box { background: #fff; border-radius: 0.6rem; padding: 0.3rem; width: min(100%, 15rem); aspect-ratio: 1; display: flex; }
        .qr-box img { width: 100%; height: 100%; display: block; }
        .url-row { display: flex; gap: 0.6rem; align-items: center; width: 100%; }
        .url-text { flex: 1; min-width: 0; overflow-wrap: anywhere; text-align: center; font-family: ui-monospace, Menlo, Consolas, monospace; font-size: 1.05rem; color: var(--accent); }
        .hint { margin: 0; font-size: 0.85rem; color: var(--muted); text-align: center; }

    </style>
    <script>
        // Interface settings (size + theme). Applied here, before first paint, to avoid a flash.
        // A remote device whose token was changed (or never accepted) goes back to the sign-in page.
        (function () {
            const f = window.fetch;
            window.fetch = function () {
                return f.apply(this, arguments).then(r => {
                    if (r.status === 401) location.reload();
                    return r;
                });
            };
        })();

        const THEMES = {
            midnight: { name: 'Midnight', scheme: 'dark', vars: {
                'bg': '#0f172a', 'card': '#1e293b', 'card-border': 'transparent', 'text': '#f8fafc', 'muted': '#cbd5e1',
                'accent': '#38bdf8', 'input-bg': '#0f172a', 'border': '#475569',
                'disp-bg': '#020617', 'disp-border': '#334155', 'disp-text': '#4ade80',
                'go': '#22c55e', 'go-hover': '#16a34a', 'stop': '#ef4444', 'stop-hover': '#dc2626',
                'btn-text': '#ffffff', 'shadow': 'rgba(0,0,0,0.5)' } },
            daylight: { name: 'Daylight', scheme: 'light', vars: {
                'bg': '#e2e8f0', 'card': '#ffffff', 'card-border': '#cbd5e1', 'text': '#0f172a', 'muted': '#475569',
                'accent': '#0369a1', 'input-bg': '#f8fafc', 'border': '#94a3b8',
                'disp-bg': '#0f172a', 'disp-border': '#475569', 'disp-text': '#4ade80',
                'go': '#15803d', 'go-hover': '#166534', 'stop': '#dc2626', 'stop-hover': '#b91c1c',
                'btn-text': '#ffffff', 'shadow': 'rgba(15,23,42,0.18)' } },
            ocean: { name: 'Ocean', scheme: 'dark', vars: {
                'bg': '#082f49', 'card': '#0c4a6e', 'card-border': 'transparent', 'text': '#f0f9ff', 'muted': '#bae6fd',
                'accent': '#67e8f9', 'input-bg': '#082f49', 'border': '#2b7ba8',
                'disp-bg': '#04202f', 'disp-border': '#0e7490', 'disp-text': '#67e8f9',
                'go': '#0d9488', 'go-hover': '#0f766e', 'stop': '#e11d48', 'stop-hover': '#be123c',
                'btn-text': '#ffffff', 'shadow': 'rgba(0,0,0,0.45)' } },
            ember: { name: 'Ember', scheme: 'dark', vars: {
                'bg': '#1c1008', 'card': '#2b1a0e', 'card-border': 'transparent', 'text': '#fff7ed', 'muted': '#fed7aa',
                'accent': '#fb923c', 'input-bg': '#1c1008', 'border': '#7c4a24',
                'disp-bg': '#0f0802', 'disp-border': '#7c2d12', 'disp-text': '#fbbf24',
                'go': '#16a34a', 'go-hover': '#15803d', 'stop': '#dc2626', 'stop-hover': '#b91c1c',
                'btn-text': '#ffffff', 'shadow': 'rgba(0,0,0,0.55)' } },
            contrast: { name: 'High Contrast', scheme: 'dark', vars: {
                'bg': '#000000', 'card': '#000000', 'card-border': '#ffffff', 'text': '#ffffff', 'muted': '#e5e5e5',
                'accent': '#ffff00', 'input-bg': '#000000', 'border': '#ffffff',
                'disp-bg': '#000000', 'disp-border': '#ffffff', 'disp-text': '#00ff00',
                'go': '#15803d', 'go-hover': '#166534', 'stop': '#b91c1c', 'stop-hover': '#991b1b',
                'btn-text': '#ffffff', 'shadow': 'rgba(0,0,0,0)' } },
            // Control-room looks. The last three are dim on purpose: a dark room, no glare.
            broadcast: { name: 'Broadcast Master Control', scheme: 'dark', vars: {
                'bg': '#0a0c0f', 'card': '#14181d', 'card-border': '#2a323b', 'text': '#e8ecf0', 'muted': '#9aa6b2',
                'accent': '#f5a623', 'input-bg': '#0a0c0f', 'border': '#3d4856',
                'disp-bg': '#000000', 'disp-border': '#3d4856', 'disp-text': '#f4f7fa', 'disp-glow': 'rgba(255,255,255,0.22)',
                'go': '#15803d', 'go-hover': '#166534', 'stop': '#dc2626', 'stop-hover': '#b91c1c',
                'btn-text': '#ffffff', 'shadow': 'rgba(0,0,0,0.6)' } },
            cockpit: { name: 'Cockpit Green', scheme: 'dark', vars: {
                'bg': '#040905', 'card': '#0a130b', 'card-border': '#1a4120', 'text': '#d1fad0', 'muted': '#86c987',
                'accent': '#4dff5e', 'input-bg': '#040905', 'border': '#2a6a33',
                'disp-bg': '#010301', 'disp-border': '#24702d', 'disp-text': '#39ff5a', 'disp-glow': 'rgba(57,255,90,0.5)',
                'go': '#15803d', 'go-hover': '#166534', 'stop': '#dc2626', 'stop-hover': '#b91c1c',
                'btn-text': '#ffffff', 'shadow': 'rgba(0,0,0,0.65)' } },
            submarine: { name: 'Submarine Red', scheme: 'dark', vars: {
                'bg': '#080000', 'card': '#140404', 'card-border': '#3d0f0c', 'text': '#ff8f84', 'muted': '#c25a50',
                'accent': '#ff4538', 'input-bg': '#080000', 'border': '#7a1f1a',
                'disp-bg': '#030000', 'disp-border': '#7a1f1a', 'disp-text': '#ff3b2e', 'disp-glow': 'rgba(255,59,46,0.55)',
                'go': '#6b1712', 'go-hover': '#8a2018', 'stop': '#c8281c', 'stop-hover': '#a82017',
                'btn-text': '#fff1ee', 'shadow': 'rgba(0,0,0,0.7)', 'logo-on': '#ff3b30' } }
        };
        const SIZES = ['100', '75', '50'];
        const SETTINGS_KEY = 'nava_tc_settings';
        const DEFAULT_SETTINGS = { size: '100', theme: 'midnight' };
        let uiSettings = Object.assign({}, DEFAULT_SETTINGS);
        try {
            const raw = localStorage.getItem(SETTINGS_KEY);
            if (raw) Object.assign(uiSettings, JSON.parse(raw));
        } catch (e) {}
        uiSettings.size = String(uiSettings.size);
        if (!SIZES.includes(uiSettings.size)) uiSettings.size = DEFAULT_SETTINGS.size;
        if (!THEMES[uiSettings.theme]) uiSettings.theme = DEFAULT_SETTINGS.theme;

        function applySettings() {
            const root = document.documentElement;
            const theme = THEMES[uiSettings.theme];
            for (const key in theme.vars) root.style.setProperty('--' + key, theme.vars[key]);
            root.style.colorScheme = theme.scheme;
            root.setAttribute('data-size', uiSettings.size);
            const meta = document.querySelector('meta[name="theme-color"]');
            if (meta) meta.setAttribute('content', theme.vars['bg']);
        }

        function saveSettings() {
            try { localStorage.setItem(SETTINGS_KEY, JSON.stringify(uiSettings)); } catch (e) {}
        }

        applySettings();
    </script>
</head>
<body>
    <div class="container">
        <div class="stage">
        <h1>
            <svg class="logo" viewBox="0 0 64 64" role="img" aria-label="{{ app_name }} logo">
                <circle cx="32" cy="32" r="29" fill="var(--disp-bg)" stroke="var(--accent)" stroke-width="3"/>
                <path d="M32 7v4M57 32h-4M32 57v-4M7 32h4" stroke="var(--accent)" stroke-width="2" stroke-linecap="round"/>
                <defs><clipPath id="logoWin"><rect x="11" y="18" width="42" height="28"/></clipPath></defs>
                <g clip-path="url(#logoWin)"><g class="wave">
                    <path id="logoWave" d="M14 24 L14 40 L17.0 40 L17.0 24 L20 24 L20 40 L26 40 L26 24 L29.0 24 L29.0 40 L32 40 L32 24 L35.0 24 L35.0 40 L38 40 L38 24 L44 24 L44 40 L47.0 40 L47.0 24 L50 24" fill="none" stroke="var(--disp-text)" stroke-width="2.2" stroke-linejoin="round" stroke-linecap="round"/>
                    <use href="#logoWave" x="36"/><use href="#logoWave" x="72"/>
                </g></g>
                <circle class="blip" cx="32" cy="15" r="2" fill="var(--disp-text)"/>
            </svg>
            <span>{{ app_name }}</span>
            <span class="ver" title="NavTime version">v{{ app_version }}</span>
        </h1>
        
        <div style="text-align: center;">
            <span id="statusBadge" class="status-badge stopped">Stopped</span>
        </div>
        
        <div class="tc-display" id="tcDisplay">00:00:00:00</div>
        <div class="lockinfo" id="lockInfo" role="status">&nbsp;</div>
        </div>

        <div class="controls">

        <div class="tabs" role="tablist">
            <button type="button" class="tab" id="tabGenBtn" role="tab" aria-selected="true" aria-controls="configForm" onclick="showTab('gen')">Generator</button>
            <button type="button" class="tab" id="tabSetBtn" role="tab" aria-selected="false" aria-controls="panelSettings" onclick="showTab('settings')">Settings</button>
            <button type="button" class="tab" id="tabConnBtn" role="tab" aria-selected="false" aria-controls="panelConnect" onclick="showTab('connect')">Connect</button>
        </div>

        <form id="configForm" role="tabpanel" aria-labelledby="tabGenBtn">
            <div class="summary" id="summaryLine"></div>
            <div class="note" id="applyNote" role="status" hidden></div>

            <div class="form-group wide">
                <label>Audio Output Device</label>
                <select id="audio_device" name="audio_device">
                    <option value="browser">This Device / Browser Audio</option>
                    <option value="default">Host Server Default Audio</option>
                </select>
            </div>

            <div class="form-group wide" id="followField">
                <label for="follow_mode">Timecode on this device</label>
                <select id="follow_mode" name="follow_mode">
                    <option value="follow">Follow the server (same timecode as the server)</option>
                    <option value="own">Use this device's own settings</option>
                </select>
            </div>

            <div class="form-group">
                <label>Time Offset (Seconds)</label>
                <input type="number" step="0.1" id="offset_seconds" name="offset_seconds" value="0">
            </div>

            <div class="actions">
                <button type="button" id="startBtn" onclick="startGenerator()">Start Generator</button>
                <button type="button" id="stopBtn" onclick="stopGenerator()">Stop</button>
                <button type="button" class="ghost-btn" id="resetTcBtn" onclick="resetTimecode()" hidden>Reset</button>
            </div>
        </form>

        <div id="panelSettings" role="tabpanel" aria-labelledby="tabSetBtn" hidden>
            <section>
                <h2>Timecode</h2>
                <div class="settings-grid">
            <div class="form-group">
                <label>Time Source</label>
                <select id="time_source" name="time_source" onchange="toggleSourceFields()">
                    <option value="pc">Clock (Synced)</option>
                    <option value="ntp">NTP Server</option>
                    <option value="server">Custom Time Server (REST JSON)</option>
                    <option value="manual">Manual Start Time</option>
                </select>
            </div>

            <div class="form-group conditional" id="manualField">
                <label>Start Time (HH:MM:SS:FF)</label>
                <input type="text" id="manual_start" name="manual_start" value="00:00:00:00" placeholder="01:00:00:00 (or 01000000)" maxlength="11">
            </div>

            <div class="form-group conditional" id="ntpField">
                <label for="ntp_preset">NTP Server</label>
                <select id="ntp_preset" aria-describedby="ntpHint">
                    <option value="pool.ntp.org">pool.ntp.org (worldwide pool, mixed strata)</option>
                    <option value="time.nist.gov">time.nist.gov (NIST, USA, stratum 1)</option>
                    <option value="time.windows.com">time.windows.com (Microsoft)</option>
                    <option value="time.apple.com">time.apple.com (Apple)</option>
                    <option value="__custom__">Other (type an address)...</option>
                </select>
                <input type="text" id="ntp_server" name="ntp_server" value="pool.ntp.org" autocomplete="off" autocapitalize="none" spellcheck="false" style="margin-top:0.5rem">
                <p class="hint" id="ntpHint"></p>
                <label for="ntp_max_stratum" style="margin-top:0.8rem">NTP Stratum</label>
                <select id="ntp_max_stratum" name="ntp_max_stratum" aria-describedby="stratumHint">
                    <option value="0">Any stratum</option>
                    <option value="1">Stratum 1 only</option>
                    <option value="2">Stratum 1 or 2 (a nearby server is fine)</option>
                </select>
                <p class="hint" id="stratumHint">With a limit, replies from servers above it are ignored, and NavTime will not start if the server is above it.</p>
            </div>

            <div class="form-group conditional" id="tzField">
                <label>Time Zone</label>
                <select id="timezone" name="timezone">
                    {{ tz_options|safe }}
                </select>
            </div>

            <div class="form-group conditional wide" id="serverField">
                <label>Time Server URL</label>
                <input type="text" id="time_server_url" name="time_server_url" placeholder="http://your-server/time">
            </div>

            <div class="form-group">
                <label>Frame Rate (FPS)</label>
                <select id="fps" name="fps" onchange="toggleSourceFields()">
                    <option value="23.976">23.976 FPS</option>
                    <option value="24">24 FPS</option>
                    <option value="25">25 FPS (PAL)</option>
                    <option value="29.97" selected>29.97 FPS</option>
                    <option value="30">30 FPS</option>
                </select>
            </div>

            <div class="form-group conditional" id="dfField">
                <label>29.97 Counting Mode</label>
                <select id="drop_frame" name="drop_frame">
                    <option value="true" selected>DF (Drop Frame)</option>
                    <option value="false">NDF (Non-Drop Frame)</option>
                </select>
            </div>

                </div>
            </section>

            <section>
                <h2>Interface</h2>
                <div class="settings-stack">
                    <div>
                        <label id="sizeLabel">Interface Size</label>
                        <div class="seg" id="sizeSeg" role="group" aria-labelledby="sizeLabel">
                            <button type="button" class="seg-btn" data-size="100" aria-pressed="true">100%</button>
                            <button type="button" class="seg-btn" data-size="75" aria-pressed="false">75%</button>
                            <button type="button" class="seg-btn" data-size="50" aria-pressed="false">50%</button>
                        </div>
                    </div>
                    <div>
                        <label id="themeLabel">Theme</label>
                        <div class="theme-grid" id="themeGrid" role="group" aria-labelledby="themeLabel"></div>
                    </div>
                </div>
            </section>

            <div class="settings-footer">
                <button type="button" class="ghost-btn" id="resetSettingsBtn">Reset to defaults</button>
                <button type="button" class="primary-btn" id="saveApplyBtn">Save and Apply</button>
            </div>
        </div>

        <div id="panelConnect" role="tabpanel" aria-labelledby="tabConnBtn" hidden>
            <div class="form-group">
                <label for="nic_select">Network adapter</label>
                <select id="nic_select" aria-describedby="connHint"></select>
            </div>
            <div class="form-group" id="tokenGroup">
                <label for="token_input">Access token for other devices</label>
                <div class="url-row">
                    <input id="token_input" type="text" maxlength="32" autocomplete="off" autocapitalize="none" spellcheck="false" aria-describedby="tokenHint" style="font-family:ui-monospace,Menlo,Consolas,monospace;letter-spacing:.1em">
                    <button type="button" class="ghost-btn" id="tokenSaveBtn">Save</button>
                    <button type="button" class="ghost-btn" id="tokenNewBtn">New</button>
                </div>
                <p class="hint" id="tokenHint">6 to 32 letters and digits. The QR code already contains it.</p>
            </div>
            <div class="qr-box" id="qrBox" hidden><img id="qrImg" alt="QR code with the NavTime address"></div>
            <div class="url-row">
                <div class="url-text" id="connUrl"></div>
                <button type="button" class="ghost-btn" id="copyUrlBtn">Copy</button>
            </div>
            <p class="hint" id="connHint"></p>
            <p class="hint" id="tsLine" hidden></p>
            <p class="hint" id="tsStatus"></p>
        </div>
        </div>
    </div>

    <script>
        const isRemoteClient = !['localhost', '127.0.0.1', '::1'].includes(window.location.hostname);

        let audioCtx = null;
        let scriptNode = null;
        let workletNode = null;     // the timecode is generated off the main thread, so page work cannot disturb it
        let audioRunId = 0;         // changes on every start and stop, so a slow start can notice it was cancelled
        let audioCfg = null;        // settings of the running browser audio, for periodic clock updates
        let workletInfo = { error: 0, slew: 0 };
        let browserRunning = false;
        let ntpFromClient = 0;      // true (NTP) time minus this device's clock, seconds
        let clockSamples = [];
        let lastRtt = 0;
        let clockTimer = null;
        let disc = null;            // FrameDiscipline for browser audio
        let followingServer = false; // this device is playing the server's timecode right now
        let followIntent = false;    // "Follow the server" is on: join, and re-join after a restart
        let followSig = '';          // which run / settings of the server we joined
        let followT0 = 0;
        let joining = false;
        let reportTimer = null;      // the device playing the timecode reports it to the server
        let holdDisplay = false;     // a device that stopped following keeps its last timecode on screen
        let serverZoneSec = null;    // the server computer's UTC offset, from /api/clock

        let ltcLevel = 1.0;
        let frameBuffer = new Float32Array(0);
        let frameReadPos = 0;
        let manualStartSod = 0;
        let manualT0 = 0;

        // ---- Fit to window ----
        // Tries a stacked and a side-by-side layout, finds the largest root font size
        // at which each one fits the window, and keeps whichever comes out bigger.
        const LAYOUTS = [
            { wide: false, minWidthRem: 23 },
            { wide: true,  minWidthRem: 46 }
        ];
        const MAX_FONT = 48;
        let fitQueued = false;
        let currentWide = false;
        let lastWidth = 0;

        function fitToWindow() {
            fitQueued = false;
            const root = document.documentElement;
            const box = document.querySelector('.container');
            const width = root.clientWidth;
            const height = window.innerHeight;
            // Below this size text is unreadable, so the page scrolls instead
            const minFont = window.matchMedia('(pointer: coarse)').matches ? 12 : 8;
            lastWidth = width;

            const fits = (px) => {
                root.style.fontSize = px + 'px';
                const style = getComputedStyle(document.body);
                const needed = box.offsetHeight + parseFloat(style.paddingTop) + parseFloat(style.paddingBottom);
                return needed <= height && root.scrollWidth <= width;
            };

            const results = [];
            LAYOUTS.forEach(layout => {
                const limit = Math.min(MAX_FONT, width / layout.minWidthRem);
                if (layout.wide && limit < minFont) return;
                box.classList.toggle('wide-layout', layout.wide);
                let lo = minFont;
                let hi = Math.max(minFont, limit);
                if (fits(hi)) {
                    lo = hi;
                } else {
                    for (let i = 0; i < 9; i++) {
                        const mid = (lo + hi) / 2;
                        if (fits(mid)) lo = mid; else hi = mid;
                    }
                }
                const ok = fits(lo);
                results.push({ wide: layout.wide, size: lo, ok: ok });
            });
            // Keep the current layout unless the other one is clearly bigger (stops flip-flopping near the switch point)
            let best = results[0];
            results.forEach(r => {
                if (r === best) return;
                const margin = r.wide === currentWide ? 1.0 : 1.15;
                const bestMargin = best.wide === currentWide ? 1.0 : 1.15;
                if ((r.ok && !best.ok) || (r.ok === best.ok && r.size / margin > best.size / bestMargin)) best = r;
            });
            currentWide = best.wide;

            box.classList.toggle('wide-layout', best.wide);
            // Interface Size is a fraction of the best fit
            const scaled = best.size * (Number(uiSettings.size) / 100);
            root.style.fontSize = Math.max(minFont, scaled) + 'px';
        }

        function scheduleFit() {
            if (fitQueued) return;
            fitQueued = true;
            requestAnimationFrame(fitToWindow);
        }

        window.addEventListener('resize', () => {
            // An on-screen keyboard only changes the height: don't shrink while typing
            const typing = document.activeElement && document.activeElement.tagName === 'INPUT';
            if (typing && window.matchMedia('(pointer: coarse)').matches &&
                document.documentElement.clientWidth === lastWidth) return;
            scheduleFit();
        });

        function toggleSourceFields() {
            const src = document.getElementById('time_source').value;
            document.getElementById('ntpField').style.display = (src === 'ntp') ? 'block' : 'none';
            document.getElementById('serverField').style.display = (src === 'server') ? 'block' : 'none';
            document.getElementById('tzField').style.display = (src === 'ntp') ? 'block' : 'none';
            document.getElementById('manualField').style.display = (src === 'manual') ? 'block' : 'none';
            const fps = parseFloat(document.getElementById('fps').value);
            document.getElementById('dfField').style.display = (fps === 29.97) ? 'block' : 'none';
            scheduleFit();
        }

        async function loadDevices() {
            const res = await fetch('/api/devices');
            const devices = await res.json();
            const select = document.getElementById('audio_device');

            select.innerHTML = `
                <option value="browser">This Device / Browser Audio (Recommended for Remote)</option>
                <option value="default">Host Server Default Audio (Server PC Out)</option>
            `;

            devices.forEach(d => {
                const opt = document.createElement('option');
                opt.value = d.id;
                opt.textContent = `Host Server: ${d.name} (${d.hostapi})`;
                select.appendChild(opt);
            });

            select.value = 'browser';
        }

        function realFps(fps) {
            if (Math.abs(fps - 23.976) < 0.01) return 24000.0 / 1001.0;
            if (Math.abs(fps - 29.97) < 0.01) return 30000.0 / 1001.0;
            return fps;
        }

        function frameToTimecode(n, nominal, drop) {
            if (drop) {
                n = ((n % 2589408) + 2589408) % 2589408;
                const d = Math.floor(n / 17982);
                const mm = n % 17982;
                n += 18 * d + (mm >= 2 ? 2 * Math.floor((mm - 2) / 1798) : 0);
            } else {
                const dayFrames = nominal * 86400;
                n = ((n % dayFrames) + dayFrames) % dayFrames;
            }
            const f = n % nominal;
            const s = Math.floor(n / nominal) % 60;
            const m = Math.floor(n / (nominal * 60)) % 60;
            const h = Math.floor(n / (nominal * 3600)) % 24;
            return [h, m, s, f];
        }

        // Typed digits only (12000000, or 1000000 for 01:00:00:00) become HH:MM:SS:FF;
        // parts with one digit (1:0:0:0) are padded. Anything else is left for the validator.
        function normalizeTimecode(text) {
            let t = String(text).trim();
            if (/^\\d+$/.test(t)) {
                if (t.length > 8) return t;
                t = t.padStart(8, '0');
                return t.match(/../g).join(':');
            }
            const parts = t.split(/[:;.]/);
            if (parts.length === 4 && parts.every(p => /^\\d{1,2}$/.test(p))) {
                return parts.map(p => p.padStart(2, '0')).join(':');
            }
            return t;
        }

        function timecodeToFrame(text, nominal, drop) {
            text = normalizeTimecode(text);
            const parts = text.replace(/;/g, ':').replace(/[.]/g, ':').trim().split(':');
            if (parts.length !== 4) throw new Error('Start time must look like HH:MM:SS:FF');
            const [h, m, s, f] = parts.map(Number);
            if ([h, m, s, f].some(isNaN) || h < 0 || h >= 24 || m < 0 || m >= 60 || s < 0 || s >= 60 || f < 0 || f >= nominal) {
                throw new Error(`Start time out of range for ${nominal} frames/sec`);
            }
            if (drop) {
                if (s === 0 && f < 2 && m % 10 !== 0) {
                    throw new Error('Frames 00 and 01 do not exist at the start of this minute in drop-frame');
                }
                const totalMinutes = 60 * h + m;
                return (h * 3600 + m * 60 + s) * 30 + f - 2 * (totalMinutes - Math.floor(totalMinutes / 10));
            }
            return (h * 3600 + m * 60 + s) * nominal + f;
        }

        function encodeSmpteFrame(h, m, s, f, nominal, drop, spf) {
            const bits = new Array(80).fill(0);
            const put = (start, count, val) => {
                for (let i = 0; i < count; i++) bits[start + i] = (val >> i) & 1;
            };
            put(0, 4, f % 10);
            put(8, 2, Math.floor(f / 10));
            bits[10] = drop ? 1 : 0;
            put(16, 4, s % 10);
            put(24, 3, Math.floor(s / 10));
            put(32, 4, m % 10);
            put(40, 3, Math.floor(m / 10));
            put(48, 4, h % 10);
            put(56, 2, Math.floor(h / 10));

            const sync = [0, 0, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 0, 1];
            for (let i = 0; i < 16; i++) bits[64 + i] = sync[i];

            const parityPos = (nominal === 25) ? 59 : 27;
            const zeros = bits.filter(b => b === 0).length;
            if (zeros % 2 === 1) bits[parityPos] = 1;

            const out = new Float32Array(spf);
            let level = ltcLevel;
            for (let i = 0; i < 80; i++) {
                const start = Math.floor((i * spf) / 80);
                const end = Math.floor(((i + 1) * spf) / 80);
                const mid = start + Math.floor((end - start) / 2);
                level = -level;
                if (bits[i] === 1) {
                    for (let j = start; j < mid; j++) out[j] = level * 0.5;
                    level = -level;
                    for (let j = mid; j < end; j++) out[j] = level * 0.5;
                } else {
                    for (let j = start; j < end; j++) out[j] = level * 0.5;
                }
            }
            ltcLevel = level;
            return out;
        }

        // ---- Clock discipline (same algorithm as the server) ----
        // LTC receivers lock to the *rate* of the signal, so frames are counted (+1 each),
        // never re-derived from the clock. A slow control loop nudges the frame length by
        // a few ppm so the count stays glued to the NTP-corrected time of day.
        const JAM_THRESHOLD = 0.5, MAX_SLEW = 300e-6, LOOP_KP = 0.01, LOOP_KI = 2e-5, ERR_FILTER = 60;

        class FrameDiscipline {
            constructor(rfps, sampleRate) {
                this.rfps = rfps;
                this.sampleRate = sampleRate;
                this.dayFrames = Math.round(86400 * rfps);
                this.frame = null;
                this.acc = 0;
                this.integral = 0;
                this.slew = 0;     // fractional rate correction (+ = running behind, speed up)
                this.error = 0;    // seconds, smoothed: wanted time of day minus the frame's
                this.jams = 0;
            }
            static wrap(x) { return ((x + 43200) % 86400 + 86400) % 86400 - 43200; }
            nextFrame(targetSod) {
                let frame = 0, err = 0;
                if (this.frame !== null) {
                    frame = this.frame + 1;
                    if (frame >= this.dayFrames) frame -= this.dayFrames;
                    err = FrameDiscipline.wrap(targetSod - frame / this.rfps);
                }
                if (this.frame === null || Math.abs(err) > JAM_THRESHOLD) {
                    if (this.frame !== null) this.jams++;
                    frame = Math.round(targetSod * this.rfps) % this.dayFrames;
                    err = FrameDiscipline.wrap(targetSod - frame / this.rfps);
                    this.integral = 0; this.slew = 0; this.acc = 0;
                    this.error = err;
                } else {
                    this.error += (err - this.error) / ERR_FILTER;
                    const limit = MAX_SLEW / LOOP_KI;
                    this.integral = Math.max(-limit, Math.min(limit, this.integral + this.error / this.rfps));
                    this.slew = Math.max(-MAX_SLEW, Math.min(MAX_SLEW, LOOP_KP * this.error + LOOP_KI * this.integral));
                }
                this.frame = frame;
                return frame;
            }
            samplesForFrame() {
                this.acc += this.sampleRate / this.rfps * (1 - this.slew);
                const n = Math.floor(this.acc);
                this.acc -= n;
                return n;
            }
        }

        // ---- AudioWorklet: generates the LTC signal on the audio thread ----
        // The page's own work (switching tabs, resizing, drawing) runs on the main thread and can
        // stall for tens of milliseconds. Generating the audio there would leave gaps, so the signal
        // is generated in an AudioWorklet, which keeps running whatever the page is doing. The same
        // functions as the fallback path are used (copied into the worklet as text).
        function ltcProcessorBody() {
            class LtcProcessor extends AudioWorkletProcessor {
                constructor(options) {
                    super();
                    const o = options.processorOptions;
                    this.o = o;
                    this.disc = new FrameDiscipline(o.rfps, sampleRate);
                    this.ntp = o.ntp; this.zoneSec = o.zoneSec; this.hw = o.hw || 0;
                    this.manualT0 = o.manualT0; this.manualStartSod = o.manualStartSod;
                    this.buf = new Float32Array(0); this.pos = 0;
                    this.anchor = 0; this.n = 0;     // wall clock minus audio clock, averaged
                    this.alive = true;
                    this.port.onmessage = (e) => {
                        const m = e.data;
                        if (m.stop) { this.alive = false; return; }
                        if (m.ntp !== undefined) this.ntp = m.ntp;
                        if (m.zoneSec !== undefined) this.zoneSec = m.zoneSec;
                        if (m.hw !== undefined) this.hw = m.hw;
                        if (m.manualT0 !== undefined) this.manualT0 = m.manualT0;
                        if (m.rejam) this.disc.frame = null;
                    };
                }
                targetSod(t) {
                    if (this.o.source === 'manual') return (this.manualStartSod + (t - this.manualT0)) % 86400.0;
                    return (((t + this.zoneSec) % 86400) + 86400) % 86400;
                }
                process(inputs, outputs) {
                    if (!this.alive) return false;
                    const out = outputs[0][0];
                    const o = this.o;
                    // The audio clock is steady but the wall clock is read in bursts, so average the difference
                    const w = Date.now() / 1000.0 - currentTime;
                    this.n++;
                    this.anchor += (w - this.anchor) / Math.min(this.n, 500);
                    const base = this.anchor + currentTime + this.ntp + o.offsetSec + this.hw;
                    for (let i = 0; i < out.length; i++) {
                        if (this.pos >= this.buf.length) {
                            const frameNo = this.disc.nextFrame(this.targetSod(base + i / sampleRate));
                            const tc = frameToTimecode(frameNo, o.nominal, o.drop);
                            const pad = (v) => String(v).padStart(2, '0');
                            const text = pad(tc[0]) + ':' + pad(tc[1]) + ':' + pad(tc[2]) + (o.drop ? ';' : ':') + pad(tc[3]);
                            this.buf = encodeSmpteFrame(tc[0], tc[1], tc[2], tc[3], o.nominal, o.drop, this.disc.samplesForFrame());
                            this.pos = 0;
                            this.port.postMessage({ tc: text, err: this.disc.error, slew: this.disc.slew });
                        }
                        out[i] = this.buf[this.pos++];
                    }
                    return true;
                }
            }
            registerProcessor('ltc-processor', LtcProcessor);
        }

        let workletUrl = null;

        async function ensureWorklet(ctx) {
            if (!ctx.audioWorklet || typeof AudioWorkletNode === 'undefined') throw new Error('no worklet');
            if (ctx.__ltcLoaded) return;
            if (!workletUrl) {
                const src = 'const JAM_THRESHOLD = 0.5, MAX_SLEW = 300e-6, LOOP_KP = 0.01, LOOP_KI = 2e-5, ERR_FILTER = 60;\\n' +
                    'let ltcLevel = 1.0;\\n' +
                    FrameDiscipline.toString() + '\\n' + realFps.toString() + '\\n' +
                    frameToTimecode.toString() + '\\n' + encodeSmpteFrame.toString() + '\\n' +
                    '(' + ltcProcessorBody.toString() + ')();\\n';
                workletUrl = URL.createObjectURL(new Blob([src], { type: 'application/javascript' }));
            }
            await ctx.audioWorklet.addModule(workletUrl);
            ctx.__ltcLoaded = true;
        }

        function zoneSecondsFor(cfg, join) {
            const fixedZone = (cfg.time_source === 'ntp' && cfg.timezone !== 'local');
            if (fixedZone) return (parseInt(cfg.timezone, 10) || 0) * 3600;
            if (join && serverZoneSec !== null) return serverZoneSec;   // the server computer's zone
            return -new Date().getTimezoneOffset() * 60;
        }

        function outputLatencyNow() {
            return (audioCtx && (audioCtx.outputLatency || audioCtx.baseLatency)) || 0;
        }

        // Tell the audio thread about clock updates (called every few seconds)
        function pushWorkletSync() {
            if (!workletNode || !audioCfg) return;
            workletNode.port.postMessage({ ntp: ntpFromClient, zoneSec: zoneSecondsFor(audioCfg.cfg, audioCfg.join),
                                           hw: outputLatencyNow() });
        }

        // Jump straight to the corrected timeline
        function rejamAudio(newManualT0) {
            if (newManualT0 !== undefined) manualT0 = newManualT0;
            if (workletNode) workletNode.port.postMessage({ rejam: true, manualT0: manualT0 });
            else if (disc) disc.frame = null;
        }

        // Offset between this device's clock and the server's NTP-corrected time. Measured
        // like NTP does (shortest round trip wins), repeated every few seconds while running.
        async function calibrateClock(count) {
            let best = null;
            for (let i = 0; i < count; i++) {
                const t0 = Date.now() / 1000.0;
                try {
                    const res = await fetch('/api/clock', { cache: 'no-store' });
                    const j = await res.json();
                    if (typeof j.utc_offset_s === 'number') serverZoneSec = j.utc_offset_s;
                    const t1 = Date.now() / 1000.0;
                    const rtt = t1 - t0;
                    if (!best || rtt < best.rtt) best = { off: j.time - (t0 + t1) / 2.0, rtt: rtt };
                } catch (e) {}
                if (i < count - 1) await new Promise(r => setTimeout(r, 80));
            }
            if (best) {
                clockSamples.push(best.off);
                if (clockSamples.length > 5) clockSamples.shift();
                const sorted = clockSamples.slice().sort((a, b) => a - b);
                ntpFromClient = sorted[Math.floor(sorted.length / 2)];
                lastRtt = best.rtt;
            }
            pushWorkletSync();
        }

        // iPhones and Android phones only allow sound to start from inside the tap on
        // Start. The audio engine is therefore created here, before any waiting, and
        // picked up again by startBrowserAudio().
        let primedCtx = null;

        function primeAudio() {
            discardPrimedAudio();
            try {
                const AudioContextClass = window.AudioContext || window.webkitAudioContext;
                primedCtx = new AudioContextClass({ sampleRate: 48000 });
                primedCtx.resume();
                const src = primedCtx.createBufferSource();       // silent blip: unlocks iOS Safari
                src.buffer = primedCtx.createBuffer(1, 1, 22050);
                src.connect(primedCtx.destination);
                src.start(0);
            } catch (e) { primedCtx = null; }
        }

        function discardPrimedAudio() {
            if (primedCtx) { try { primedCtx.close(); } catch (e) {} primedCtx = null; }
        }

        async function startBrowserAudio(config, join) {
            stopBrowserAudio(true);
            const myRun = audioRunId;
            const AudioContextClass = window.AudioContext || window.webkitAudioContext;
            if (primedCtx) {
                if (audioCtx && audioCtx !== primedCtx) { try { audioCtx.close(); } catch (e) {} }
                audioCtx = primedCtx;
                primedCtx = null;
            } else if (!audioCtx) {
                audioCtx = new AudioContextClass({ sampleRate: 48000 });
            }
            if (audioCtx.state === 'suspended') audioCtx.resume();

            // Load the audio-thread generator first, so the start time below is not delayed by it
            let useWorklet = true;
            try { await ensureWorklet(audioCtx); } catch (e) { useWorklet = false; }
            if (myRun !== audioRunId) return;      // Stop was pressed while loading

            const sampleRate = audioCtx.sampleRate;
            const fps = config.fps;
            const rfps = realFps(fps);
            const nominal = Math.round(fps);
            const drop = Boolean(config.drop_frame) && nominal === 30 && rfps !== 30.0;
            const offsetSec = config.offset_seconds || 0;
            const tzHours = parseInt(config.timezone, 10) || 0;

            ltcLevel = 1.0;
            frameBuffer = new Float32Array(0);
            frameReadPos = 0;
            disc = new FrameDiscipline(rfps, sampleRate);

            // "True" time as this device sees it: own clock plus the measured offset
            const trueNow = () => Date.now() / 1000.0 + ntpFromClient;
            if (config.time_source === 'manual') {
                if (join) {
                    // Count from the same moment as the server
                    manualStartSod = join.manualStartSod;
                    manualT0 = join.manualT0;
                } else {
                    const startFrame = timecodeToFrame(config.manual_start, nominal, drop);
                    manualStartSod = startFrame / rfps;
                    manualT0 = trueNow();
                    // Tell the server, so devices that follow it count from the same moment
                    fetch('/api/anchor', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                                           body: JSON.stringify({ t0: manualT0 }) }).catch(() => {});
                }
            }

            const targetSod = (t) => {
                if (config.time_source === 'manual') {
                    return (manualStartSod + (t - manualT0)) % 86400.0;
                }
                const fixedZone = (config.time_source === 'ntp' && config.timezone !== 'local');
                const zoneSec = fixedZone ? tzHours * 3600
                    : (join && serverZoneSec !== null) ? serverZoneSec   // the server computer's zone
                    : -new Date(t * 1000).getTimezoneOffset() * 60;
                return (((t + zoneSec) % 86400) + 86400) % 86400;
            };

            audioCfg = { cfg: config, join: join };
            if (useWorklet) {
                workletNode = new AudioWorkletNode(audioCtx, 'ltc-processor', {
                    numberOfInputs: 0, numberOfOutputs: 1, outputChannelCount: [1],
                    processorOptions: {
                        rfps: rfps, nominal: nominal, drop: drop, offsetSec: offsetSec, source: config.time_source,
                        ntp: ntpFromClient, zoneSec: zoneSecondsFor(config, join), hw: outputLatencyNow(),
                        manualT0: manualT0, manualStartSod: manualStartSod
                    }
                });
                workletNode.port.onmessage = (e) => {
                    const m = e.data;
                    if (m.tc !== undefined) {
                        document.getElementById('tcDisplay').textContent = m.tc;
                        workletInfo = { error: m.err, slew: m.slew };
                    }
                };
                workletNode.connect(audioCtx.destination);
                browserRunning = true;
                if (!join) {
                    reportTimer = setInterval(() => {
                        fetch('/api/report', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                            body: JSON.stringify({ timecode: document.getElementById('tcDisplay').textContent }) }).catch(() => {});
                    }, 500);
                }
                return;
            }

            scriptNode = audioCtx.createScriptProcessor(2048, 0, 1);
            scriptNode.onaudioprocess = (e) => {
                if (!browserRunning) return;
                const out = e.outputBuffer.getChannelData(0);
                // When the first sample of this buffer will reach the speaker
                let queued = e.playbackTime - audioCtx.currentTime;
                if (!isFinite(queued) || queued < 0 || queued > 1) queued = 2048 / sampleRate;
                const hardware = audioCtx.outputLatency || audioCtx.baseLatency || 0;
                const bufferStart = trueNow() + offsetSec + queued + hardware;

                for (let i = 0; i < out.length; i++) {
                    if (frameReadPos >= frameBuffer.length) {
                        const heardAt = bufferStart + i / sampleRate;
                        const frameNo = disc.nextFrame(targetSod(heardAt));
                        const [h, m, s, f] = frameToTimecode(frameNo, nominal, drop);

                        const sep = drop ? ';' : ':';
                        const pad = (n) => String(n).padStart(2, '0');
                        document.getElementById('tcDisplay').textContent = `${pad(h)}:${pad(m)}:${pad(s)}${sep}${pad(f)}`;

                        frameBuffer = encodeSmpteFrame(h, m, s, f, nominal, drop, disc.samplesForFrame());
                        frameReadPos = 0;
                    }
                    out[i] = frameBuffer[frameReadPos++];
                }
            };

            scriptNode.connect(audioCtx.destination);
            browserRunning = true;
            if (!join) {
                reportTimer = setInterval(() => {
                    fetch('/api/report', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ timecode: document.getElementById('tcDisplay').textContent }) }).catch(() => {});
                }, 500);
            }
        }

        function stopBrowserAudio(keepCtx) {
            browserRunning = false;
            audioRunId++;
            if (workletNode) {
                try { workletNode.port.postMessage({ stop: true }); workletNode.disconnect(); } catch (e) {}
                workletNode = null;
            }
            audioCfg = null;
            clearInterval(clockTimer);
            clockTimer = null;
            clearInterval(reportTimer);
            reportTimer = null;
            if (scriptNode) {
                scriptNode.disconnect();
                scriptNode = null;
            }
            if (audioCtx && !keepCtx) {
                audioCtx.close();
                audioCtx = null;
            }
        }

        // ---- Follow the server: join, and chase again after the server stops or restarts ----
        function serverSignature(st) {
            return [st.run_id, st.time_source, st.fps, st.drop_frame, st.timezone, st.manual_start_sod].join('|');
        }

        async function joinServer(st) {
            joining = true;
            try {
                stopBrowserAudio(true);          // keep the audio engine: phones only allow starting it on a tap
                await calibrateClock(clockSamples.length ? 3 : 6);
                const offset = parseFloat(document.getElementById('offset_seconds').value) || 0;
                await startBrowserAudio({
                    time_source: st.time_source, fps: st.fps, drop_frame: st.drop_frame,
                    timezone: st.timezone, manual_start: st.manual_start, offset_seconds: offset
                }, { manualStartSod: st.manual_start_sod, manualT0: st.manual_t0 });
                clockTimer = setInterval(() => calibrateClock(2), 10000);
                followSig = serverSignature(st);
                followT0 = st.manual_t0;
                followingServer = true;
            } catch (err) {
                followSig = '';
            } finally {
                joining = false;
            }
        }

        async function followTick(st) {
            if (joining) return;
            if (!st.running) {
                // Server stopped: go quiet but keep following, and join again when it restarts
                if (browserRunning) stopBrowserAudio(true);
                followingServer = false;
                followSig = '';
                return;
            }
            if (browserRunning && serverSignature(st) === followSig) {
                // Same run: only the starting moment of a manual timecode may still be refined
                if (st.time_source === 'manual' && Math.abs(st.manual_t0 - followT0) > 0.005) {
                    followT0 = st.manual_t0;
                    rejamAudio(st.manual_t0);      // jump straight to the corrected timeline
                }
                return;
            }
            await joinServer(st);                // first join, or the server restarted / changed settings
        }

        function readConfig() {
            return {
                time_source: document.getElementById('time_source').value,
                ntp_server: document.getElementById('ntp_server').value,
                ntp_max_stratum: parseInt(document.getElementById('ntp_max_stratum').value, 10) || 0,
                time_server_url: document.getElementById('time_server_url').value,
                fps: parseFloat(document.getElementById('fps').value),
                drop_frame: document.getElementById('drop_frame').value === 'true',
                manual_start: document.getElementById('manual_start').value,
                timezone: document.getElementById('timezone').value,
                audio_device: document.getElementById('audio_device').value,
                offset_seconds: parseFloat(document.getElementById('offset_seconds').value) || 0
            };
        }

        async function startGenerator(opts) {
            const restart = !!(opts && opts.restart);   // Save and Apply restarts; the Start button never does
            if (!restart) {
                // Already running (here or on another device), or already following: Start does nothing.
                // Only Stop ends the timecode.
                if (browserRunning || followIntent) return;
                try {
                    const cur = await (await fetch('/api/status', { cache: 'no-store' })).json();
                    // A device that follows the server may join a running generator; any other Start does nothing
                    if (cur.running && !followsServer()) { updateStateUI(cur); return; }
                } catch (err) {}
            }
            if (document.getElementById('audio_device').value === 'browser' &&
                !(audioCtx && audioCtx.state === 'running')) primeAudio();
            else discardPrimedAudio();
            const data = readConfig();
            if (restart) data.restart = true;

            if (!restart && data.audio_device === 'browser' && document.getElementById('follow_mode').value === 'follow') {
                // Follow the server: join its generator now, or as soon as it starts, and keep
                // following through stops and restarts until Stop is pressed on this device.
                stopBrowserAudio();
                audioCtx = primedCtx; primedCtx = null;
                followIntent = true;
                followSig = '';
                clockSamples = [];
                try {
                    const st = await (await fetch('/api/status', { cache: 'no-store' })).json();
                    await followTick(st);
                    updateStateUI(st);
                } catch (err) {}
                return;
            }
            followIntent = false;
            followingServer = false;
            holdDisplay = false;
            stopBrowserAudio(true);

            const res = await fetch('/api/start', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(data)
            });
            const result = await res.json();

            if (!res.ok) {
                discardPrimedAudio();
                alert(result.error || 'Could not start the generator');
                return;
            }

            if (data.audio_device === 'browser') {
                try {
                    clockSamples = [];
                    await calibrateClock(6);
                    await startBrowserAudio(data);
                    // Keep following the server's NTP clock for as long as it runs
                    clockTimer = setInterval(() => calibrateClock(2), 10000);
                } catch (err) {
                    alert(err.message);
                    await stopGenerator();
                    return;
                }
            } else {
                stopBrowserAudio();
            }

            updateStateUI(result);
        }

        async function stopGenerator() {
            const wasPlaying = browserRunning;   // this device was playing the timecode
            stopBrowserAudio();
            if (followIntent || followingServer) {
                // This device only follows: stopping it leaves the server's generator running
                followIntent = false;
                followingServer = false;
                holdDisplay = true;     // keep the last timecode on screen while the server runs on
                updateStateUI(await (await fetch('/api/status', { cache: 'no-store' })).json());
                return;
            }
            const tc = wasPlaying ? document.getElementById('tcDisplay').textContent : null;
            const res = await fetch('/api/stop', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                                                    body: JSON.stringify({ timecode: tc }) });
            const result = await res.json();
            updateStateUI(result);
        }

        // Automatically turn off generator and close socket/streams when browser/tab exits
        window.addEventListener('pagehide', () => {
            stopBrowserAudio();
            if (!followingServer && !followIntent) navigator.sendBeacon('/api/stop');
            // Local window closed: ask the server to quit (it waits a few seconds
            // so a page reload, which polls /api/status again, cancels the shutdown).
            if (!isRemoteClient) navigator.sendBeacon('/api/shutdown');
        });

        let lastBadge = 'Stopped';

        function followsServer() {
            return document.getElementById('audio_device').value === 'browser' &&
                document.getElementById('follow_mode').value === 'follow';
        }

        // Following the server never starts a generator on this device, it only joins the server's
        function updateStartLabel() {
            document.getElementById('startBtn').textContent = followsServer() ? 'Start' : 'Start Generator';
        }

        function updateStateUI(st) {
            updateStartLabel();
            const badge = document.getElementById('statusBadge');
            const active = st.running || browserRunning;
            document.querySelector('.logo').classList.toggle('logo-on', !!active);
            document.getElementById('startBtn').disabled = !!(browserRunning || followIntent || (st.running && !followsServer()));
            if (active) {
                badge.className = 'status-badge running';
                badge.textContent = browserRunning ? 'Running (This Device Audio)'
                    : (st.audio_device === 'browser' ? 'Running (Another Device)' : 'Running (Server Audio)');
            } else {
                badge.className = 'status-badge stopped';
                badge.textContent = followIntent ? 'Waiting for server' : 'Stopped';
            }
            if (badge.textContent !== lastBadge) {
                lastBadge = badge.textContent;
                scheduleFit();
            }
        }

        // Shows how closely the output follows the clock (smoothed) and how much it is steering
        function updateLockInfo(st) {
            const el = document.getElementById('lockInfo');
            let text = '';
            const sign = (v, digits) => (v >= 0 ? '+' : '\u2212') + Math.abs(v).toFixed(digits);
            if (browserRunning && (workletNode || disc)) {
                const dv = workletNode ? workletInfo : disc;
                text = (followingServer ? 'Following server \u00b7 ' : '') +
                    `Phase ${sign(dv.error * 1000, 1)} ms \u00b7 rate ${sign(dv.slew * 1e6, 0)} ppm`;
            } else if (followIntent) {
                text = 'Following server \u00b7 waiting for it to start';
            } else if (st.running && st.audio_device !== 'browser') {
                text = `Phase ${sign(st.phase_error_ms, 1)} ms \u00b7 rate ${sign(st.slew_ppm, 0)} ppm`;
            }
            if (text && st.time_source === 'ntp') {
                if (st.ntp_ok === false) {
                    text += ' \u00b7 ' + (st.ntp_note || 'NTP unreachable') + ', holding last offset';
                } else if (st.ntp_stratum) {
                    text += ' \u00b7 NTP stratum ' + st.ntp_stratum;
                }
            }
            // The line keeps its space when empty, so the layout does not jump when it appears
            const shown = text || '\u00a0';
            if (el.textContent !== shown) el.textContent = shown;
        }

        // The window shows the timecode the server holds: the running value, and after Stop the
        // value where it stopped. In Manual Start Time, Reset (or Save and Apply while stopped)
        // sets it back to the start time.
        function startTimecodeText() {
            let text = normalizeTimecode(savedGen.manual_start);
            const f = parseFloat(savedGen.fps);
            if (savedGen.drop_frame === 'true' && Math.abs(f - 29.97) < 0.01) {
                text = text.replace(/:(\\d\\d)$/, ';$1');
            }
            return text;
        }

        async function postTimecode(text) {
            try {
                await fetch('/api/timecode', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                                               body: JSON.stringify({ timecode: text }) });
            } catch (e) {}
            document.getElementById('tcDisplay').textContent = text;
        }

        async function resetTimecode() {
            if (savedGen.time_source === 'manual') await postTimecode(startTimecodeText());
        }

        function showIdleTimecode(st) {
            if (holdDisplay && st && st.running) return;
            holdDisplay = false;
            if (st && st.current_timecode) document.getElementById('tcDisplay').textContent = st.current_timecode;
        }

        // Reset is offered while stopped in Manual Start Time
        function updateResetButton(st) {
            const idle = !!st && !st.running && !browserRunning && !followIntent;
            document.getElementById('resetTcBtn').hidden = !(idle && savedGen.time_source === 'manual');
        }

        async function pollStatus() {
            try {
                const res = await fetch('/api/status');
                const st = await res.json();
                if (followIntent) await followTick(st);
                lastStatus = st;
                updateSummary();
                updateStateUI(st);
                if (!browserRunning) showIdleTimecode(st);
                updateResetButton(st);
                updateLockInfo(st);
            } catch (e) {}
        }

        // ---- Timecode settings (source, frame rate, DF/NDF): saved with "Save and Apply" ----
        const GEN_KEY = 'nava_tc_generator';
        const GEN_FIELDS = ['time_source', 'manual_start', 'ntp_server', 'ntp_max_stratum', 'timezone', 'time_server_url', 'fps', 'drop_frame'];
        const GEN_DEFAULTS = { time_source: 'pc', manual_start: '00:00:00:00', ntp_server: 'pool.ntp.org', ntp_max_stratum: '0',
                               timezone: 'local', time_server_url: '', fps: '29.97', drop_frame: 'true' };
        let savedGen = Object.assign({}, GEN_DEFAULTS);
        let noteTimer = null;

        // The four listed servers are fixed. "Other" unlocks the address box for any server.
        const NTP_PRESETS = ['pool.ntp.org', 'time.nist.gov', 'time.windows.com', 'time.apple.com'];

        function syncNtpPreset(fromPreset) {
            const sel = document.getElementById('ntp_preset');
            const box = document.getElementById('ntp_server');
            const hint = document.getElementById('ntpHint');
            if (fromPreset) {
                if (sel.value !== '__custom__') box.value = sel.value;
                else { box.readOnly = false; box.focus(); }
            } else {
                sel.value = NTP_PRESETS.includes(box.value.trim().toLowerCase()) ? box.value.trim().toLowerCase() : '__custom__';
            }
            const custom = sel.value === '__custom__';
            box.readOnly = !custom;
            box.style.opacity = custom ? '' : '0.7';
            hint.textContent = custom ? 'Type the address of any NTP server.' : 'Choose "Other" to type a different server.';
        }

        function readGenFields() {
            const v = {};
            GEN_FIELDS.forEach(f => { v[f] = document.getElementById(f).value; });
            return v;
        }

        function writeGenFields(v) {
            GEN_FIELDS.forEach(f => {
                const el = document.getElementById(f);
                el.value = v[f];
                if (el.tagName === 'SELECT' && el.selectedIndex < 0) el.value = GEN_DEFAULTS[f];
            });
            syncNtpPreset(false);
            toggleSourceFields();
        }

        document.getElementById('ntp_preset').addEventListener('change', () => syncNtpPreset(true));

        function loadGenSettings() {
            try {
                const raw = localStorage.getItem(GEN_KEY);
                if (raw) Object.assign(savedGen, JSON.parse(raw));
            } catch (e) {}
            writeGenFields(savedGen);
        }

        let lastStatus = null;

        function updateSummary() {
            const line = document.getElementById('summaryLine');
            const following = document.getElementById('audio_device').value === 'browser' &&
                document.getElementById('follow_mode').value === 'follow';
            let text, hidden = false;
            if (following) {
                // This device uses the server's settings: show the frame rate the server is generating
                const st = lastStatus;
                if (st && st.running) {
                    text = 'Server: ' + st.fps + ' fps';
                    if (Math.abs(st.fps - 29.97) < 0.01) text += st.drop_frame ? ' DF' : ' NDF';
                } else {
                    text = '';
                    hidden = true;
                }
            } else {
                const src = document.getElementById('time_source');
                const fps = document.getElementById('fps').value;
                text = src.options[src.selectedIndex].text + '  \u00b7  ' + fps + ' fps';
                if (parseFloat(fps) === 29.97) {
                    text += document.getElementById('drop_frame').value === 'true' ? ' DF' : ' NDF';
                }
            }
            const shown = text || '\u00a0';
            if (line.textContent !== shown) line.textContent = shown;
            line.style.visibility = hidden ? 'hidden' : '';
        }

        function showNote(msg) {
            const note = document.getElementById('applyNote');
            note.textContent = msg;
            note.hidden = false;
            scheduleFit();
            clearTimeout(noteTimer);
            noteTimer = setTimeout(() => { note.hidden = true; scheduleFit(); }, 5000);
        }

        async function saveAndApply() {
            const v = readGenFields();
            v.manual_start = normalizeTimecode(v.manual_start);
            document.getElementById('manual_start').value = v.manual_start;
            if (v.time_source === 'manual') {
                if (!/^\\d{1,2}[:;.]\\d{2}[:;.]\\d{2}[:;.]\\d{2}$/.test(v.manual_start.trim())) {
                    alert('Start time must look like HH:MM:SS:FF');
                    return;
                }
                try {   // frame number valid for this frame rate (and for drop-frame)?
                    const f = parseFloat(v.fps), nominal = Math.round(f), rf = realFps(f);
                    timecodeToFrame(v.manual_start, nominal, v.drop_frame === 'true' && nominal === 30 && rf !== 30.0);
                } catch (err) {
                    alert(err.message);
                    return;
                }
            }
            savedGen = v;
            try { localStorage.setItem(GEN_KEY, JSON.stringify(savedGen)); } catch (e) {}
            saveSettings();
            showTab('gen');

            // A running generator takes the new settings straight away
            let st = null;
            try { st = await (await fetch('/api/status', { cache: 'no-store' })).json(); } catch (e) {}
            if (!browserRunning) showIdleTimecode(st);
            if (browserRunning && !followingServer) {
                showNote('Settings saved and applied to the running generator.');
                await startGenerator({ restart: true });
            } else if (st && st.running && st.audio_device !== 'browser') {
                const data = readConfig();
                data.audio_device = st.audio_device;
                data.restart = true;
                const res = await fetch('/api/start', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                                                        body: JSON.stringify(data) });
                const result = await res.json();
                if (!res.ok) { alert(result.error || 'Could not apply the settings'); return; }
                updateStateUI(result);
                showNote('Settings saved and applied to the running generator.');
            } else if (followIntent || followingServer) {
                showNote('Settings saved. This device follows the server, so they apply when it stops following.');
            } else if (st && st.running) {
                showNote('Settings saved. Another device is generating, so apply them on that device.');
            } else {
                // Stopped: in Manual Start Time the window goes to the start time that was entered
                if (v.time_source === 'manual') await postTimecode(startTimecodeText());
                showNote('Settings saved and applied.');
            }
        }

        function showTab(name) {
            if (name !== 'settings') {
                // Leaving Settings: drop any timecode edits that were not saved
                writeGenFields(savedGen);
                updateSummary();
            }
            const panels = { gen: 'configForm', settings: 'panelSettings', connect: 'panelConnect' };
            const buttons = { gen: 'tabGenBtn', settings: 'tabSetBtn', connect: 'tabConnBtn' };
            Object.keys(panels).forEach(k => {
                document.getElementById(panels[k]).hidden = (k !== name);
                document.getElementById(buttons[k]).setAttribute('aria-selected', k === name ? 'true' : 'false');
            });
            if (name === 'connect') loadNetwork();   // adapters can change (Wi-Fi joined, cable plugged in)
            scheduleFit();
        }

        // ---- Connect tab: pick a network adapter, show its address as a QR code ----
        const NIC_KEY = 'nava_tc_nic';
        let netInfo = null;

        function chosenNic() {
            if (!netInfo || !netInfo.choices.length) return null;
            let saved = null;
            try { saved = localStorage.getItem(NIC_KEY); } catch (e) {}
            if (isRemoteClient) {   // already connected: show the address this device is using
                const mine = netInfo.choices.find(c => c.ip === window.location.hostname
                    || (c.dns_name && c.dns_name === window.location.hostname));
                if (mine) return mine;
            }
            return netInfo.choices.find(c => c.ip === saved)
                || netInfo.choices.find(c => c.default)
                || netInfo.choices[0];
        }

        function renderConnect() {
            const sel = document.getElementById('nic_select');
            const qrBox = document.getElementById('qrBox');
            const img = document.getElementById('qrImg');
            const urlEl = document.getElementById('connUrl');
            const hint = document.getElementById('connHint');
            const copyBtn = document.getElementById('copyUrlBtn');
            sel.innerHTML = '';
            sel.closest('.form-group').hidden = isRemoteClient;   // the adapter is chosen on the server computer
            document.getElementById('tokenGroup').hidden = isRemoteClient;   // only the server computer shows or changes the token
            if (!netInfo || !netInfo.choices.length) {
                sel.disabled = true;
                qrBox.hidden = true; copyBtn.hidden = true;
                urlEl.textContent = '';
                hint.textContent = 'No network connection found. Connect this computer to Wi-Fi or Ethernet, then open this tab again.';
                scheduleFit();
                return;
            }
            const current = chosenNic();
            netInfo.choices.forEach(c => {
                const opt = document.createElement('option');
                opt.value = c.ip;
                opt.textContent = (c.name ? c.name + ' \u2013 ' : '') + c.ip
                    + (c.vpn ? ' (' + c.vpn + ', remote access)' : c.default ? ' (default)' : c.linklocal ? ' (no network)' : '');
                sel.appendChild(opt);
            });
            sel.value = current.ip;
            sel.disabled = netInfo.choices.length < 2;
            urlEl.textContent = current.url;
            copyBtn.hidden = false;
            const tsLine = document.getElementById('tsLine');
            tsLine.hidden = !current.dns_name;
            tsLine.textContent = current.dns_name ? 'Or by name: http://' + current.dns_name + ':' + netInfo.port : '';
            const tsStatus = document.getElementById('tsStatus');
            const ts = netInfo.tailscale || {};
            const hasTsChoice = netInfo.choices.some(c => c.tailscale);
            const hasVpnChoice = netInfo.choices.some(c => c.vpn);
            tsStatus.hidden = isRemoteClient;
            if (ts.running) {
                tsStatus.textContent = 'Tailscale: connected' + (ts.name ? ' as ' + ts.name : '') + ' (' + ts.ip + '). Pick it in Network adapter to get a QR code for devices outside this network.';
            } else if (hasTsChoice) {
                tsStatus.textContent = 'Tailscale: adapter found. Pick it in Network adapter to get a QR code for devices outside this network.';
            } else if (hasVpnChoice) {
                tsStatus.textContent = 'ZeroTier: adapter found. Pick it in Network adapter to get a QR code for devices outside this network.';
            } else if (ts.installed) {
                tsStatus.textContent = 'Tailscale: installed, but not signed in or turned off on this computer.';
            } else {
                tsStatus.textContent = 'Remote access: to reach NavTime from outside this network without opening the router, install Tailscale (tailscale.com) or ZeroTier (zerotier.com) on this computer and on the other device, join the same account or network, then open this tab again.';
            }
            if (netInfo.local_only) {
                qrBox.hidden = true;
                hint.textContent = 'NavTime is listening on this computer only (NAVA_HOST is set to a local address), so other devices cannot connect.';
            } else if (!netInfo.qr_available) {
                qrBox.hidden = true;
                hint.textContent = 'Type the address above into the other device. The QR code library (the segno folder next to NavTime.py) is missing.';
            } else {
                qrBox.hidden = false;
                img.onload = scheduleFit;
                img.src = '/api/qr?ip=' + encodeURIComponent(current.ip) + '&t=' + Date.now();
                hint.textContent = current.vpn
                    ? 'Remote access: the other device needs ' + current.vpn + (current.vpn === 'Tailscale' ? ' running and signed in to the same account' : ' running and joined to the same network') + '. Then scan this code or open the address, from any network. The access token is still required, and the QR code carries it.'
                    : 'Scan with the iPhone or Android camera. The other device must be on the same network as this adapter. Other devices need the access token, which the QR code carries. Use a network you trust.';
            }
            scheduleFit();
        }

        async function loadToken() {
            if (isRemoteClient) return;
            try {
                const r = await (await fetch('/api/token', { cache: 'no-store' })).json();
                document.getElementById('token_input').value = r.token || '';
            } catch (e) {}
        }

        async function sendToken(body) {
            const hint = document.getElementById('tokenHint');
            try {
                const res = await fetch('/api/token', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
                const r = await res.json();
                if (!res.ok) { hint.textContent = r.error || 'Could not change the token.'; return; }
                document.getElementById('token_input').value = r.token;
                hint.textContent = 'Saved. Devices already signed in must sign in again. The QR code has the new token.';
                renderConnect();
            } catch (e) { hint.textContent = 'Could not change the token.'; }
        }

        async function loadNetwork() {
            loadToken();
            try {
                const res = await fetch('/api/network', { cache: 'no-store' });
                netInfo = await res.json();
            } catch (e) { netInfo = null; }
            renderConnect();
        }

        // "Timecode on this device": follow the server, or use this device's own settings.
        // A phone or tablet defaults to following; the choice is remembered per browser.
        const FOLLOW_KEY = 'nava_tc_follow';

        function initFollowUI() {
            const sel = document.getElementById('follow_mode');
            let saved = null;
            try { saved = localStorage.getItem(FOLLOW_KEY); } catch (e) {}
            sel.value = (saved === 'follow' || saved === 'own') ? saved : (isRemoteClient ? 'follow' : 'own');
            const refresh = () => {
                const browser = document.getElementById('audio_device').value === 'browser';
                document.getElementById('followField').style.display = browser ? '' : 'none';
                updateStartLabel();
                updateSummary();
                if (lastStatus) updateStateUI(lastStatus);
            };
            sel.addEventListener('change', () => {
                try { localStorage.setItem(FOLLOW_KEY, sel.value); } catch (e) {}
                updateStartLabel();
                updateSummary();
                if (lastStatus) updateStateUI(lastStatus);
            });
            document.getElementById('audio_device').addEventListener('change', refresh);
            refresh();
            window.refreshFollowField = refresh;   // loadDevices() rebuilds the audio list
        }

        function initConnectUI() {
            document.getElementById('tokenSaveBtn').addEventListener('click', () => {
                const v = document.getElementById('token_input').value.trim();
                if (!/^[A-Za-z0-9]{6,32}$/.test(v)) {
                    document.getElementById('tokenHint').textContent = 'The token must be 6 to 32 letters and digits, with no spaces or symbols.';
                    return;
                }
                sendToken({ token: v });
            });
            document.getElementById('tokenNewBtn').addEventListener('click', () => sendToken({ generate: true }));
            document.getElementById('nic_select').addEventListener('change', (e) => {
                try { localStorage.setItem(NIC_KEY, e.target.value); } catch (err) {}
                renderConnect();
            });
            document.getElementById('copyUrlBtn').addEventListener('click', async () => {
                const btn = document.getElementById('copyUrlBtn');
                const text = document.getElementById('connUrl').textContent;
                try { await navigator.clipboard.writeText(text); btn.textContent = 'Copied'; }
                catch (e) {
                    const r = document.createRange(); r.selectNodeContents(document.getElementById('connUrl'));
                    const sel = window.getSelection(); sel.removeAllRanges(); sel.addRange(r);
                    btn.textContent = 'Press Ctrl+C';
                }
                setTimeout(() => { btn.textContent = 'Copy'; }, 1800);
            });
        }

        function refreshSettingsUI() {
            document.querySelectorAll('#sizeSeg .seg-btn').forEach(b => {
                b.setAttribute('aria-pressed', b.dataset.size === uiSettings.size ? 'true' : 'false');
            });
            document.querySelectorAll('#themeGrid .theme-card').forEach(b => {
                b.setAttribute('aria-pressed', b.dataset.theme === uiSettings.theme ? 'true' : 'false');
            });
        }

        function changeSettings(patch) {
            Object.assign(uiSettings, patch);
            applySettings();
            saveSettings();
            refreshSettingsUI();
            scheduleFit();
        }

        function initSettingsUI() {
            document.querySelectorAll('#sizeSeg .seg-btn').forEach(b => {
                b.addEventListener('click', () => changeSettings({ size: b.dataset.size }));
            });

            const grid = document.getElementById('themeGrid');
            Object.keys(THEMES).forEach(key => {
                const t = THEMES[key];
                const btn = document.createElement('button');
                btn.type = 'button';
                btn.className = 'theme-card';
                btn.dataset.theme = key;
                btn.style.background = t.vars['bg'];
                btn.style.color = t.vars['text'];

                const chips = document.createElement('span');
                chips.className = 'chips';
                ['card', 'accent', 'disp-text', 'go'].forEach(c => {
                    const dot = document.createElement('i');
                    dot.style.background = t.vars[c];
                    chips.appendChild(dot);
                });
                const label = document.createElement('span');
                label.className = 'tname';
                label.textContent = t.name;

                btn.appendChild(chips);
                btn.appendChild(label);
                btn.addEventListener('click', () => changeSettings({ theme: key }));
                grid.appendChild(btn);
            });

            document.getElementById('resetSettingsBtn').addEventListener('click', () => {
                writeGenFields(GEN_DEFAULTS);          // takes effect once Save and Apply is pressed
                changeSettings(DEFAULT_SETTINGS);      // size and theme preview and save immediately
            });
            document.getElementById('saveApplyBtn').addEventListener('click', saveAndApply);
            refreshSettingsUI();
        }

        loadGenSettings();
        updateSummary();
        initSettingsUI();
        initConnectUI();
        initFollowUI();
        document.getElementById('manual_start').addEventListener('change', (e) => {
            e.target.value = normalizeTimecode(e.target.value);
        });
        fitToWindow();
        loadDevices();
        // A fresh server in Manual Start Time: show the saved start time, not 00:00:00:00
        fetch('/api/status', { cache: 'no-store' }).then(r => r.json()).then(st => {
            if (!st.running && savedGen.time_source === 'manual' && st.current_timecode === '00:00:00:00') {
                postTimecode(startTimecodeText());
            }
        }).catch(() => {});
        setInterval(pollStatus, 250);
    </script>
</body>
</html>
"""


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


def _has_valid_cookie():
    got = request.cookies.get(COOKIE_NAME, "")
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
    resp.set_cookie(COOKIE_NAME, _cookie_value(), max_age=60 * 60 * 24 * 30,
                    httponly=True, samesite="Lax")
    return resp


LOGIN_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ app_name }} - sign in</title>
<link rel="icon" href="/favicon.ico">
<style>
body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0f172a;color:#f8fafc;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
form{width:min(92vw,22rem);background:#1e293b;border-radius:1rem;padding:1.6rem;box-shadow:0 10px 30px rgba(0,0,0,.5)}
h1{margin:0 0 .3rem;font-size:1.4rem;color:#38bdf8}
p{margin:.2rem 0 1rem;color:#cbd5e1;font-size:.95rem}
input{width:100%;box-sizing:border-box;padding:.8rem;font-size:1.3rem;letter-spacing:.15em;text-align:center;border-radius:.6rem;border:1px solid #475569;background:#0f172a;color:#f8fafc}
button{width:100%;margin-top:.9rem;padding:.8rem;font-size:1.05rem;font-weight:700;border:0;border-radius:.6rem;background:#22c55e;color:#fff}
.err{color:#fca5a5;margin:.7rem 0 0;font-size:.95rem}
</style></head><body>
<form method="post" action="/login">
<h1>{{ app_name }}</h1>
<p>Enter the access token shown on the Connect tab of the computer running {{ app_name }}.</p>
<input name="token" autocomplete="off" autocapitalize="none" autocorrect="off" spellcheck="false" minlength="6" maxlength="32" pattern="[A-Za-z0-9]{6,32}" inputmode="text" autofocus required>
<button type="submit">Sign in</button>
{% if error %}<div class="err" role="alert">{{ error }}</div>{% endif %}
</form></body></html>"""


def login_page(error=None, status=200):
    html = render_template_string(LOGIN_PAGE, app_name=APP_NAME, error=error)
    return Response(html, status=status, mimetype="text/html", headers={"Cache-Control": "no-store"})


@app.before_request
def require_token():
    """Other devices must sign in. The computer running NavTime is always trusted."""
    if is_local_request():
        return None
    path = request.path
    if path in ("/login", "/favicon.ico") or path.startswith("/assets/"):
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
    return render_template_string(HTML_TEMPLATE, tz_options=TZ_OPTIONS, app_name=APP_NAME, app_version=APP_VERSION)


@app.route("/favicon.ico")
def favicon():
    return send_from_directory(resource_path("assets"), "favicon.ico")


@app.route("/assets/<path:name>")
def assets(name):
    return send_from_directory(resource_path("assets"), name)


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
    """Best estimate of true time (NTP-corrected). Browsers poll this to stay in step."""
    return jsonify({
        "time": time.time() + state["clock_offset"],
        "ntp_ok": state["ntp_ok"],
        "ntp_stratum": state["ntp_stratum"],
        "ntp_note": state["ntp_note"],
        "sync_delay_ms": state["sync_delay_ms"],
        "utc_offset_s": datetime.datetime.now().astimezone().utcoffset().total_seconds(),
    })


@app.route("/api/network")
def network_info():
    """Adapters and URLs for the Connect tab."""
    choices = network_choices()
    return jsonify({
        "port": SERVER_PORT,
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
    segno.make(f"http://{ip}:{SERVER_PORT}/?token={get_token()}", error="m").save(
        buf, kind="svg", scale=8, border=3, dark="#000000", light="#ffffff", xmldecl=False)
    return Response(buf.getvalue(), mimetype="image/svg+xml",
                    headers={"Cache-Control": "no-store"})


@app.route("/api/version")
def get_version():
    return jsonify({"name": APP_NAME, "version": APP_VERSION})


@app.route("/api/status")
def get_status():
    if is_local_request():
        cancel_shutdown()  # a live local page (or a reload) keeps the server running
    return jsonify(state)


@app.route("/api/start", methods=["POST"])
def start_generator():
    global audio_thread
    req_data = request.json or {}
    audio_device = req_data.get("audio_device", "default")

    restart = bool(req_data.get("restart"))   # Save and Apply while the generator is running
    if state["running"] and not restart:
        # Already running: pressing Start again changes nothing. Only Stop ends it.
        return jsonify({**state, "server_time": time.time()})

    if audio_device != "browser" and sd is None:
        return jsonify({
            "error": "Audio library (PortAudio) is not available on this server. Select 'This Device / Browser Audio' instead."
        }), 500

    state["time_source"] = req_data.get("time_source", "pc")
    state["ntp_server"] = (str(req_data.get("ntp_server") or "").strip() or "pool.ntp.org")
    try:
        state["ntp_max_stratum"] = max(0, min(2, int(req_data.get("ntp_max_stratum", 0))))
    except (TypeError, ValueError):
        state["ntp_max_stratum"] = 0
    state["time_server_url"] = req_data.get("time_server_url", "")
    state["fps"] = float(req_data.get("fps", 30.0))
    state["drop_frame"] = bool(req_data.get("drop_frame", False))
    state["manual_start"] = str(req_data.get("manual_start", "00:00:00:00"))
    state["timezone"] = str(req_data.get("timezone", "local"))
    state["audio_device"] = audio_device
    state["offset_seconds"] = float(req_data.get("offset_seconds", 0.0))

    if state["time_source"] == "ntp":
        try:
            get_tz(state["timezone"])
        except ValueError as e:
            return jsonify({"error": str(e)}), 400

    if state["time_source"] == "manual":
        nominal = int(round(state["fps"]))
        drop = state["drop_frame"] and abs(state["fps"] - 29.97) < 0.01
        try:
            start_frame = timecode_to_frame(state["manual_start"], nominal, drop)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        state["manual_start_sod"] = start_frame / real_fps(state["fps"])
        h, m, sec, fr = frame_to_timecode(start_frame, nominal, drop)
        # The display shows the start time from the moment Start is pressed
        state["current_timecode"] = f"{h:02d}:{m:02d}:{sec:02d}{';' if drop else ':'}{fr:02d}"

    if restart and state["running"]:
        # Stop the running audio thread, then start again with the new settings
        state["running"] = False
        if audio_thread is not None and audio_thread.is_alive():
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


@app.route("/api/anchor", methods=["POST"])
def set_anchor():
    """A phone or tablet that starts Manual Start Time reports the true time at which its
    first frame is heard, so devices that follow the server count from the same moment."""
    t0 = (request.json or {}).get("t0")
    try:
        t0 = float(t0)
    except (TypeError, ValueError):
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
    tc = str((request.get_json(silent=True) or {}).get("timecode", ""))
    if state["running"] and state["audio_device"] == "browser" and TIMECODE_RE.match(tc):
        state["current_timecode"] = tc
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


def find_app_mode_browser():
    """Returns the path of a Chromium-based browser that supports --app=, or None."""
    names = ["chrome", "google-chrome", "google-chrome-stable", "chromium",
             "chromium-browser", "msedge", "microsoft-edge", "brave", "brave-browser"]
    for name in names:
        path = shutil.which(name)
        if path:
            return path

    candidates = []
    if sys.platform == "win32":
        roots = [os.environ.get(k) for k in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
        for root in filter(None, roots):
            candidates += [
                os.path.join(root, "Google", "Chrome", "Application", "chrome.exe"),
                os.path.join(root, "Microsoft", "Edge", "Application", "msedge.exe"),
                os.path.join(root, "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
            ]
    elif sys.platform == "darwin":
        candidates = [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def open_browser_when_ready(port, url, timeout=15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                break
        except OSError:
            time.sleep(0.2)

    # App mode: a standalone window with no tabs or address bar.
    # Falls back to the default browser if no Chromium-based browser is found.
    browser = find_app_mode_browser()
    if browser:
        try:
            subprocess.Popen(
                [browser, f"--app={url}", "--window-size=720,900"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return
        except OSError:
            pass
    webbrowser.open(url)


if __name__ == "__main__":
    host = os.environ.get("NAVA_HOST", "0.0.0.0")
    try:
        preferred_port = int(os.environ.get("NAVA_PORT", "5050"))
    except ValueError:
        preferred_port = 5050

    port = find_free_port(host, preferred_port)
    url = f"http://127.0.0.1:{port}"
    BIND_HOST, SERVER_PORT = host, port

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
                print(f"\n Scan with a phone camera to open {best['url']}\n")
                segno.make(f"{best['url']}/?token={get_token()}", error="m").terminal(compact=True, border=2)
                print()
        except Exception:
            pass
    print(f" Access token for other devices: {get_token()}")
    print(" Close this window (or press Ctrl+C) to quit.")
    print("=" * 56)

    if os.environ.get("NAVA_NO_BROWSER") != "1":
        threading.Thread(
            target=open_browser_when_ready, args=(port, url), daemon=True
        ).start()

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