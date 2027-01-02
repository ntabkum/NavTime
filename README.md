# NavTime

SMPTE LTC timecode generator with a browser interface. Version **1.1.0**.

## Run from source
    pip install -r requirements.txt
    python NavTime.py

## Follow the server, or own settings

Another device always plays through its own output (its speakers, headphones or whatever is connected to it), never through the server computer. Its **Timecode on this device** setting has three choices:

- **Follow the server** plays the server's timecode. The device's Start and Stop only join and leave; the server keeps running.
- **Use this device's own settings** is a separate generator. **Start**, **Stop**, **Save and Apply** and closing the page affect that device only, and it can use its own time source while the server uses another. NTP and time server sources are still measured by the server computer, so the device needs to stay connected to keep correcting its clock.
- **Follow and Control** plays the server's timecode and also works the server. Start, Stop and the timecode settings are shared with the server: Start starts the server's generator (a generator that is already running is joined, not restarted), Stop stops it for everyone, and Save and Apply changes the server's settings and restarts it if it is running. The server's own window and every other controlling device show the same settings. The device's Time Offset stays its own. Where the server computer itself plays the audio, set its **Audio Output Device** to a host device; a window playing in its own browser stops and restarts with the server.

## HTTPS

NavTime serves plain HTTP on port 5050 and HTTPS on port 5443 (or the next free port). Use the HTTPS address on phones and other computers: browsers only allow the audio-thread timecode generator on a secure page. Over plain HTTP a remote device still works, but a busy or backgrounded page can cause audio glitches. The Connect tab and its QR code use HTTPS unless you pick **Plain (HTTP)**.

Running from source needs two packages for this: `pip install -r requirements.txt`.

**The browser warning.** NavTime makes its own certificate, so each device warns once. You can continue past the warning, or install NavTime's certificate on the device from `https://<server-ip>:5443/ca.crt`:

* **iPhone, iPad:** open the address in Safari and allow the download. Install it under Settings > Profile Downloaded, then turn it on under Settings > General > About > Certificate Trust Settings.
* **Windows:** open the file, choose Install Certificate, and place it in Trusted Root Certification Authorities.
* **macOS:** add it in Keychain Access and set it to Always Trust.
* **Android:** Settings > Security > Install a certificate > CA certificate (the wording differs between phones).

Install it only on devices you control. The certificate authority is limited to private network addresses and local names, and its private key (`ca.key`, in NavTime's settings folder) never leaves the server computer.

**Your own certificate.** Put two PEM files in NavTime's settings folder and restart NavTime:

* `custom.crt`: your certificate, followed by any intermediate certificates
* `custom.key`: its private key, without a password

The settings folder is `%APPDATA%\NavTime` on Windows, `~/Library/Application Support/NavTime` on macOS and `~/.config/NavTime` on Linux. You can point `NAVA_TLS_CERT` and `NAVA_TLS_KEY` at the files instead.

The QR code and Connect tab then use the name in the certificate, or its IP address if it has no name, such as a certificate for your WAN IP. That name or address must lead to the server. For a wildcard certificate NavTime uses `<computer name>.<domain>`; to choose another name, write it in `custom_host.txt` in the same folder or set `NAVA_TLS_HOST`. A renewed certificate is picked up within a minute, without a restart. If the files cannot be used, NavTime falls back to its own certificate and says why on the Connect tab.

To convert a `.pfx` file (each command asks for its password):

```
openssl pkcs12 -in my.pfx -nokeys -out custom.crt
openssl pkcs12 -in my.pfx -nocerts -nodes -out custom.key
```

**Access by WAN IP.** Forward TCP port 5443 on your router to the server, using the same port number outside and in. Do not forward port 5050: plain HTTP would send the access token unencrypted. Use a long token (up to 32 characters), and limit the allowed source addresses on the router if it can. Devices on your own network need the router to support NAT loopback to use the WAN address. Tailscale or ZeroTier avoid opening a port at all.

**Tailscale without warnings.** Tailscale can give the server a certificate that devices already trust. Enable HTTPS certificates in your Tailscale admin console, run `tailscale serve --bg 5050` on the server, and open the `https://<computer>.<tailnet>.ts.net` address it prints. The access token is still required. Do not use `tailscale funnel`, which makes the page public.

| Variable | Effect |
|---|---|
| `NAVA_HTTPS_PORT` | Preferred HTTPS port (default 5443) |
| `NAVA_HTTPS=0` | Turn HTTPS off |

## How the code is organised

The program has an engine and a user interface that meet at a small, fixed boundary. The timecode code that runs inside a browser has its own file.

| Part | Files | What it owns |
|---|---|---|
| **Engine** | `navtime_engine.py`, `navtime_https.py` | Timecode maths and the LTC encoder, the clock discipline loop, NTP and time server sync, server audio, the access token and sign-in, network and Tailscale detection, and the web API (`/api/...`). No HTML. |
| **UI** | `navtime_ui.py`, `ui/`, `assets/` | The pages (`ui/index.html`, `ui/login.html`), styles (`ui/style.css`), themes (`ui/theme.js`), page behaviour (`ui/app.js`), the icons, and the code that opens the window. No timing logic. |
| **Browser timecode** | `ui/ltc.js` | The generator a browser uses when it plays the LTC itself: encoder, clock discipline, audio output and clock sync. It does not touch the page. It sits in `ui/` only so that it is served to browsers. |
| Entry point | `NavTime.py` | The name and version (the release workflow edits `APP_VERSION` here), and it starts the engine with the UI's window opener. |

The boundary, so that either side can change on its own:

* The UI reaches the engine only through the JSON API (`/api/...`). Change a field name or meaning there and the UI has to follow; anything else in the engine can change freely.
* To change only how things look or behave on the page, leave `ui/ltc.js` alone. The functions `ui/app.js` uses from it are listed at the top of that file.
* The LTC encoder and clock discipline exist twice, in `navtime_engine.py` and in `ui/ltc.js`. A change to LTC behaviour has to be made in both.
* The engine calls only these UI functions: `render_index`, `render_login`, `send_ui_file`, `send_asset` and `open_window` (listed at the top of `navtime_ui.py`).

Changing the look, layout, themes or wording means editing `ui/` only. Changing clock, NTP, audio or network behaviour means editing `navtime_engine.py` only. The `ui/` folder is read on each request, so when running from source a UI change shows up on reload without restarting.

## Connect a phone or tablet
Open the **Connect** tab. Pick the network adapter (Wi-Fi, Ethernet, ...) that the other device
shares and scan the QR code with the iPhone or Android camera. The adapter list refreshes each
time the tab is opened, and the choice is remembered per browser. NavTime still listens on every
adapter unless `NAVA_HOST` is set; the picker chooses which address is shown.

**Access token.** Every device except the computer running NavTime must sign in with a token of 6 to 32
letters and digits. A random 8-character token is created the first time NavTime runs and is kept in
`token.txt` in the NavTime settings folder (`%APPDATA%\NavTime`, `~/Library/Application Support/NavTime`
or `~/.config/NavTime`). The QR code already contains it, so scanning signs the phone in. A device that
opens the address by hand sees a sign-in page and types the token. Change it with **Save** or **New** on
the Connect tab (devices signed in with the old token must sign in again), or set `NAVA_TOKEN` before
starting. After 5 wrong tries a device waits a minute. The token is sent over plain HTTP, so still use a
network you trust. The QR code library (`segno`, BSD licence) is bundled in the `segno/` folder, so nothing extra needs installing. On the phone, set the screen to stay awake while it plays.

## Remote access over Tailscale (outside your network)

Tailscale gives every device you sign in a private address (100.x.x.x) and encrypts the traffic between them, so you do not open any port on the router. NavTime already listens on every adapter, so Tailscale needs no setup in NavTime.

1. Install Tailscale on the NavTime computer and on each phone, tablet or PC that will connect (tailscale.com/download). Sign in to the same account on all of them.
2. In NavTime, open the **Connect** tab and pick the adapter marked **Tailscale, remote access**. The QR code and address change to the Tailscale address. If MagicDNS is on, the machine name is shown as well, for example `http://studio-pc.your-tailnet.ts.net:5050`.
3. On the other device, make sure Tailscale is turned on, then scan the QR code or open the address. It works from any network, including mobile data. The access token is still required, and the QR code carries it.

Notes:

- On Windows, the first time NavTime runs it asks to be allowed through the firewall. Allow both Private and Public networks, because Tailscale's adapter is often classed as Public. Otherwise Tailscale devices cannot connect.
- To accept only Tailscale devices, start NavTime with `NAVA_HOST` set to the computer's Tailscale address (for example `NAVA_HOST=100.101.102.103`). The local window is then not reachable on 127.0.0.1, so use that only for a computer with no screen.
- A request that arrives through a proxy or tunnel on the same computer (`tailscale serve`, `tailscale funnel`, Caddy, nginx, Cloudflare Tunnel) is **not** treated as the local window. It carries `X-Forwarded-*` headers, and NavTime asks for the token as it would for any other device.
- Timing over a long distance: the clock offset of a remote device is only as good as the round trip allows (up to half the round-trip time, with the fastest of 5 trips kept). Tailscale can relay through a distant server when two devices cannot connect directly, which adds delay. For frame-accurate sync between sites, run one NavTime per site on the same NTP source.

## Follow the server
On the Generator tab, **Timecode on this device** offers *Follow the server* (the default on a phone or
tablet), *Use this device's own settings* or *Follow and Control* (see above). A follower joins the generator
that is already running: same frame rate, counting mode, time source and time zone, and for Manual Start
Time the same starting moment, so every device shows the same timecode. Stopping or closing a follower
leaves the server running. If nothing is running yet, a follower waits and joins when the server starts.

## Build the apps
Releases are built by GitHub Actions (`.github/workflows/build.yml`) for
**macOS 15**, **macOS latest** (both Apple Silicon), **macOS 15 Intel** and **Windows x64**.
To run from source on an Intel Mac, install with `pip install --only-binary=cryptography -r requirements.txt`.

The workflow never starts by itself: committing, pushing or tagging does nothing.

To publish a release:
1. Commit your changes.
2. On GitHub open **Actions → Build and release NavTime → Run workflow**.
3. Type the **Release version** (for example `1.2.0`), or leave it empty to use `APP_VERSION` from `NavTime.py`.

The workflow builds all three apps, smoke-tests each one, and attaches the zips plus
`SHA256SUMS.txt` to the GitHub release `v<version>` (creating the tag, or replacing the files if
that release already exists). A version typed at run time is not written back to the repository, so
update `APP_VERSION` in `NavTime.py` when you want the source to match.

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

## NTP servers
With the **NTP Server** time source, pick one of four built-in servers (`pool.ntp.org`, `time.nist.gov`, `time.windows.com`, `time.apple.com`). The list itself is fixed; choose **Other** to type any server address.
