# NavTime

SMPTE LTC timecode generator with a browser interface. Version **1.1.0**.

## Run from source
    pip install -r requirements.txt
    python NavTime.py

## Connect a phone or tablet
Open the **Connect** tab. Pick the network adapter (Wi-Fi, Ethernet, ...) that the other device
shares and scan the QR code with the iPhone or Android camera. The adapter list refreshes each
time the tab is opened, and the choice is remembered per browser. NavTime still listens on every
adapter unless `NAVA_HOST` is set; the picker chooses which address is shown. There is no
password, so use a trusted network. The QR code library (`segno`, BSD licence) is bundled in the `segno/` folder, so nothing extra needs installing. On the phone, set the screen to stay awake while it plays.

## Follow the server
On the Generator tab, **Timecode on this device** (shown for Browser Audio) offers *Follow the server*
(the default on a phone or tablet) or *Use this device's own settings*. A follower joins the generator
that is already running: same frame rate, counting mode, time source and time zone, and for Manual Start
Time the same starting moment, so every device shows the same timecode. Stopping or closing a follower
leaves the server running. If nothing is running yet, the device starts the generator with its own settings.

## Build the apps
Releases are built by GitHub Actions (`.github/workflows/build.yml`) for
**macOS 15**, **macOS latest** (both Apple Silicon) and **Windows x64**.

To publish a release:
1. Set `APP_VERSION` in `NavTime.py` (and the version numbers in `version_info.txt`).
2. Commit, then tag and push:

       git tag v1.1.0
       git push origin v1.1.0

The workflow builds all three apps, smoke-tests each one, and attaches the zips
plus `SHA256SUMS.txt` to a GitHub release. Pull requests build and test without
releasing. Running it by hand from the Actions tab also builds and publishes (or updates) the
release `v<APP_VERSION>` from that commit.

Build locally: `pip install -r requirements-build.txt && pyinstaller NavTime.spec`

## Icons
`assets/icon.svg` and `assets/favicon.svg` are the sources. Run
`pip install cairosvg pillow && python tools/make_icons.py` to regenerate the
favicons, touch icon, web manifest, `NavTime.ico` (Windows) and `NavTime.icns` (macOS).

## Timing: no frame skips, no drift
LTC receivers lock to the *rate* of the signal, so NavTime counts frames (+1 each, never
repeated or skipped) instead of re-reading the clock for every frame. A slow control loop
(`FrameDiscipline`, same code in Python and JavaScript) shortens or lengthens frames by a few
ppm, at most 300 ppm, so the count stays on the NTP-corrected time of day even though the sound
card's crystal is a little off. A jump larger than 0.5 s (start-up, a clock step, DST) re-jams the counter.

- NTP is measured with the round-trip delay removed, using the fastest of 4 readings and the
  median of the last 5 syncs, and refreshed every 30 s in every audio mode.
- Browser audio re-measures its offset to the server every 10 s (`/api/clock`).
- The line under the timecode shows the smoothed phase error and the current rate correction.
- Allow about 10 minutes after Start for the loop to settle fully (to about 1 ms).
- **Time Offset** trims the absolute alignment (for example the latency of an audio interface).
