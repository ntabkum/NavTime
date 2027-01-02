"""NavTime user interface: everything the person sees.

This module and the ui/ folder are the whole UI. The engine (navtime_engine.py) only calls the
functions below and serves the JSON API the pages use, so the look of the app can be changed here
without touching the engine.

    ui/index.html   the page (Jinja: app_name, app_version, tz_options)
    ui/style.css    styles and theme variables
    ui/theme.js     themes and interface settings, applied before the first paint
    ui/app.js       the page's behaviour (talks to the engine through /api/...)
    ui/login.html   the sign-in page for other devices (self-contained)
    assets/         icons and the web manifest

The contract with the engine:
    render_index(app_name, app_version)   -> HTML for "/"
    render_login(app_name, error)         -> HTML for the sign-in page
    send_ui_file(name), send_asset(name)  -> static files
    open_window(port, url)                -> opens the window on the computer running NavTime
"""
import os
import shutil
import socket
import subprocess
import sys
import time
import webbrowser

from flask import abort, make_response, render_template_string, send_from_directory


def _base():
    """Folder of bundled files: next to this script, or inside the PyInstaller bundle."""
    return getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))


UI_DIR = os.path.join(_base(), "ui")
ASSETS_DIR = os.path.join(_base(), "assets")


def _read(name):
    with open(os.path.join(UI_DIR, name), encoding="utf-8") as f:
        return f.read()


def _time_zone_options():
    return '<option value="local">Local (Server PC\'s time zone)</option>' + "".join(
        f'<option value="{h}">{"UTC" if h == 0 else f"UTC{h:+d}"}</option>'
        for h in range(12, -13, -1)
    )


def render_index(app_name, app_version):
    return render_template_string(_read("index.html"), tz_options=_time_zone_options(),
                                  app_name=app_name, app_version=app_version)


def render_login(app_name, error=None):
    return render_template_string(_read("login.html"), app_name=app_name, error=error)


def send_ui_file(name):
    """style.css, theme.js, app.js. Never cached, so an updated UI is picked up at once."""
    if name.lower().endswith((".html", ".htm")):   # the page templates are rendered, never sent raw
        abort(404)
    resp = make_response(send_from_directory(UI_DIR, name))
    resp.headers["Cache-Control"] = "no-cache"
    return resp


def send_asset(name):
    return send_from_directory(ASSETS_DIR, name)


# ---- The window on the computer running NavTime ----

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


def open_window(port, url, timeout=15.0):
    """Waits for the server, then opens NavTime in its own window."""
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
                # The window may start the audio by itself when a remote device starts the timecode
                [browser, f"--app={url}", "--window-size=720,900",
                 "--autoplay-policy=no-user-gesture-required"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return
        except OSError:
            pass
    webbrowser.open(url)
