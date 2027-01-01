"""NavTime: SMPTE LTC timecode generator. This is the entry point.

    navtime_engine.py   clock, timecode, NTP, audio, network, web API   (no UI)
    navtime_ui.py       the UI module, and the ui/ folder it serves     (no engine logic)

Run it with:  python NavTime.py
"""
import navtime_engine as engine
import navtime_ui as ui

APP_NAME = "NavTime"
APP_VERSION = "1.1.0"   # the release workflow changes this line

engine.configure(APP_NAME, APP_VERSION)

if __name__ == "__main__":
    engine.main(open_window=ui.open_window)
