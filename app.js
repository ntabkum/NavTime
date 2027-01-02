        const isRemoteClient = !['localhost', '127.0.0.1', '::1'].includes(window.location.hostname);

        // The generator (ltc.js) hands over each timecode it plays; this puts it on screen
        onLtcTimecode = (text) => { document.getElementById('tcDisplay').textContent = text; };

        let followingServer = false; // this device is playing the server's timecode right now
        let controlJoined = false;   // Follow and Control: this device has joined the server's generator
        let followIntent = false;    // "Follow the server" is on: join, and re-join after a restart
        let followSig = '';          // which run / settings of the server we joined
        let followT0 = 0;
        let joining = false;
        let holdDisplay = false;     // a device that stopped following keeps its last timecode on screen


        // ---- Fit to window ----
        // Tries a stacked and a side-by-side layout, finds the largest root font size
        // at which each one fits the window, and keeps whichever comes out bigger.
        const LAYOUTS = [
            { wide: false, minWidthRem: 23 },
            { wide: true,  minWidthRem: 56 }
        ];
        const MAX_FONT = 48;
        let fitQueued = false;
        let currentWide = false;
        let lastWidth = 0;
        let lastFitKey = '';      // window size at the last layout decision
        let redecide = true;      // force a new stacked / side-by-side decision
        let lastAppliedKey = '';  // what the current scale was computed for

        function fitToWindow() {
            // Measure without a page scroll bar. One that happens to be showing makes the window look
            // narrower than it is; once it goes, no size seems to fit and the scale drops to the minimum.
            const root = document.documentElement;
            root.style.overflow = 'hidden';
            try { fitCard(); } finally { root.style.overflow = ''; }
        }

        function fitCard() {
            fitQueued = false;
            const root = document.documentElement;
            const box = document.querySelector('.container');
            const width = root.clientWidth;
            const height = window.innerHeight;
            // Below this size text is unreadable, so the page scrolls instead
            const minFont = window.matchMedia('(pointer: coarse)').matches ? 12 : 8;
            lastWidth = width;
            // Stacked or side by side is decided only when the window changes size (or on the first
            // run). A change of content, such as a note appearing or a tab being opened, keeps the
            // layout it has and only adjusts the size so that everything still fits.
            const fitKey = width + 'x' + height;
            const decide = redecide || fitKey !== lastFitKey;
            redecide = false;
            lastFitKey = fitKey;

            // The layout never flips by itself. A device that is not an iPhone or iPad keeps the layout
            // chosen in Settings (first use: the shape the window has). An iPhone or iPad follows the browser.
            let choice = uiSettings.layout;
            if (IS_IOS) choice = width > height ? 'landscape' : 'portrait';
            else if (!choice) {
                choice = width > height ? 'landscape' : 'portrait';
                uiSettings.layout = choice;
                saveSettings();
                refreshSettingsUI();
            }
            const wantWide = choice === 'landscape';

            // The scale is a function of the window, the Layout and the Text Size, nothing else.
            // Opening a tab, changing the time source or any other change of content never refits,
            // so the size cannot drift from one tab to the next.
            const appliedKey = [width, height, choice, uiSettings.text, minFont].join('|');
            if (!decide && appliedKey === lastAppliedKey) return;

            const panels = box.querySelector('.panels');
            panels.style.removeProperty('--panel-h');
            const pageHeight = () => {
                const style = getComputedStyle(document.body);
                return box.offsetHeight + parseFloat(style.paddingTop) + parseFloat(style.paddingBottom);
            };
            const fits = (px) => {
                root.style.fontSize = px + 'px';
                return pageHeight() <= height && root.scrollWidth <= width;
            };

            // Tries both layouts with the Settings and Connect area at full height or, for small
            // windows, shrunk to the Generator tab (those two then scroll inside it)
            const pick = (compact) => {
                box.classList.toggle('compact-panels', compact);
                const results = [];
                LAYOUTS.forEach(layout => {
                    if (layout.wide !== wantWide) return;
                    const limit = Math.min(MAX_FONT, width / layout.minWidthRem);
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
                    results.push({ wide: layout.wide, size: lo, ok: fits(lo), compact: compact });
                });
                if (!results.length) return null;
                // Keep the current layout unless the other one is clearly bigger (stops flip-flopping near the switch point)
                let best = results[0];
                results.forEach(r => {
                    if (r === best) return;
                    const margin = r.wide === currentWide ? 1.0 : 1.15;
                    const bestMargin = best.wide === currentWide ? 1.0 : 1.15;
                    if ((r.ok && !best.ok) || (r.ok === best.ok && r.size / margin > best.size / bestMargin)) best = r;
                });
                return best;
            };

            let best = pick(false);
            if (!best) { redecide = true; fitCard(); return; }
            // Small window: text would be tiny, so give the Generator tab the room instead
            const SMALL = window.matchMedia('(pointer: coarse)').matches ? 14 : 13;
            if (best.size < SMALL) {
                // Text stays at the SMALL size while the shorter panels allow it, then shrinks. The
                // size never jumps as the window is dragged past this point.
                const alt = pick(true);
                if (alt && (alt.size > best.size || !best.ok)) {
                    best = alt;
                    if (best.size > SMALL) best.size = SMALL;
                }
            }
            box.classList.toggle('compact-panels', !!best.compact);
            currentWide = best.wide;

            box.classList.toggle('wide-layout', best.wide);
            // The interface always scales itself to the window
            let px = Math.max(minFont, best.size);
            // Check the result for real: a scroll bar that appeared, or a font that measured differently,
            // must not leave the card running off the window
            for (let guard = 0; guard < 20 && px > minFont && !fits(px); guard++) px = Math.max(minFont, px * 0.97);
            root.style.fontSize = px + 'px';
            // Shorter panels still use whatever height is left, up to their normal height
            if (best.compact) {
                const spare = height - pageHeight();
                if (spare > 1) {
                    panels.style.setProperty('--panel-h',
                        Math.floor(Math.min(31.5 * px, panels.offsetHeight + spare - 1)) + 'px');
                }
            }
            lastAppliedKey = appliedKey;
        }

        function scheduleFit() {
            if (fitQueued) return;
            fitQueued = true;
            requestAnimationFrame(fitToWindow);
            // A window that is hidden or being moved can hold back animation frames: do not wait for one
            setTimeout(() => { if (fitQueued) fitToWindow(); }, 300);
        }
        if (document.fonts && document.fonts.ready) document.fonts.ready.then(() => { redecide = true; scheduleFit(); });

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
            const select = document.getElementById('audio_device');
            if (isRemoteClient) {
                // Another device plays through its own output only (its speakers, headphones or
                // whatever is connected to it), never through the server computer
                select.innerHTML = '<option value="browser">This Device</option>';
                select.value = 'browser';
                select.closest('.form-group').hidden = true;
                if (window.refreshFollowField) window.refreshFollowField();
                return;
            }
            const res = await fetch('/api/devices');
            const devices = await res.json();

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

        // ---- Follow the server: join, and chase again after the server stops or restarts ----
        function serverSignature(st) {
            return [st.run_id, st.time_source, st.fps, st.drop_frame, st.timezone, st.manual_start_sod].join('|');
        }

        async function joinServer(st) {
            joining = true;
            try {
                stopBrowserAudio(true);          // keep the audio engine: phones only allow starting it on a tap
                await calibrateClock(hasClockSync() ? 3 : 6);
                const offset = parseFloat(document.getElementById('offset_seconds').value) || 0;
                await startBrowserAudio({
                    time_source: st.time_source, fps: st.fps, drop_frame: st.drop_frame,
                    timezone: st.timezone, manual_start: st.manual_start, offset_seconds: offset
                }, { manualStartSod: st.manual_start_sod, manualT0: st.manual_t0 });
                startClockSync();
                followSig = serverSignature(st);
                followT0 = st.manual_t0;
                followingServer = true;
                controlJoined = true;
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

        // A device other than the server computer, playing its own audio with its own settings, is a
        // separate generator. It never starts, stops or changes the server's, and the server's
        // state never blocks it.
        let soloRunning = false;

        function ownGenerator() {
            return soloRunning || (isRemoteClient && document.getElementById('audio_device').value === 'browser'
                && document.getElementById('follow_mode').value === 'own');
        }

        // "Follow and Control": this device follows the server's timecode and also works the server's
        // Start, Stop and settings. The settings it shows and saves are the server's own.
        function controlsServer() {
            return isRemoteClient && document.getElementById('follow_mode').value === 'control';
        }

        // Playing the server's generator, whether or not this device also controls it
        function joinsServer() { return followsServer() || controlsServer(); }

        function activeGen() { return controlsServer() ? sharedGen : savedGen; }

        function configBody(v, offset, audio) {
            return {
                time_source: v.time_source, ntp_server: v.ntp_server, time_server_url: v.time_server_url,
                ntp_max_stratum: parseInt(v.ntp_max_stratum, 10) || 0, fps: parseFloat(v.fps),
                drop_frame: v.drop_frame === 'true', manual_start: v.manual_start, timezone: v.timezone,
                offset_seconds: offset, audio_device: audio
            };
        }

        let publishing = false;

        async function postConfig(body) {
            publishing = true;
            try {
                const res = await fetch('/api/config', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                                                         body: JSON.stringify(body) });
                const result = await res.json();
                if (res.ok) seenRev = result.rev;
            } catch (e) {
            } finally {
                publishing = false;
            }
        }

        // The server computer's window shares its settings with the devices that control it
        function publishHostConfig() {
            if (isRemoteClient) return;
            return postConfig(configBody(savedGen, parseFloat(document.getElementById('offset_seconds').value) || 0,
                                         document.getElementById('audio_device').value));
        }

        function sharedStartData() { return configBody(sharedGen, sharedOffset, sharedAudio); }

        // Another device changed the shared settings: the server's window and every device that
        // controls it show the new ones
        function adoptSharedConfig(st) {
            const c = st.host_config;
            if (!c || st.config_rev === seenRev) return;
            // Not while the settings are being edited here
            if (document.getElementById('tabSetBtn').getAttribute('aria-selected') === 'true') return;
            seenRev = st.config_rev;
            const g = {
                time_source: String(c.time_source), ntp_server: String(c.ntp_server),
                ntp_max_stratum: String(c.ntp_max_stratum || 0), timezone: String(c.timezone),
                time_server_url: String(c.time_server_url || ''), fps: String(c.fps),
                drop_frame: String(!!c.drop_frame), manual_start: String(c.manual_start)
            };
            sharedGen = g;
            sharedOffset = Number(c.offset_seconds) || 0;
            sharedAudio = c.audio_device || 'browser';
            if (!isRemoteClient) {          // the server's own window: the shared settings are its own
                savedGen = g;
                try { localStorage.setItem(GEN_KEY, JSON.stringify(savedGen)); } catch (e) {}
                writeGenFields(g);
                updateSummary();
            } else if (controlsServer()) {
                writeGenFields(g);
                updateSummary();
            }
        }

        // The run this window is playing itself, so that a remote Stop or Save ends or renews it here too
        let localRunId = 0;
        let startingLocal = false;

        async function obeyRemoteChange(st) {
            if (isRemoteClient || !browserRunning || followingServer || followIntent || !localRunId
                    || startingLocal || joining) return;
            if (!st.running) {
                if (st.run_id >= localRunId) { localRunId = 0; stopBrowserAudio(); }
            } else if (st.run_id > localRunId) {
                if (st.audio_device !== 'browser') { localRunId = 0; stopBrowserAudio(); return; }
                localRunId = st.run_id;     // another device restarted it with new settings: play those
                await joinServer(st);
                followingServer = false;
                controlJoined = false;
            }
        }

        // A device that follows the server plays a run that another device starts, without a tap on Start.
        // Browsers only let a page make sound after the person has touched it, so the first tap or click
        // on the page gets the audio ready (phones need the audio to be set up during a tap). Runs that
        // are already going at that moment, and one that this device left with Stop, are joined with Start.
        let armed = false;
        let armedRunId;          // undefined until the first status reading after the audio is ready
        let leftRunId = -1;      // the run that this device stopped following

        function armAudio() {
            if (!isRemoteClient || !joinsServer()) return;
            if (!audioCtx && !primedCtx) primeAudio();     // again after an audio engine was closed
            if (!armed) { armed = true; armedRunId = undefined; }
        }
        document.addEventListener('pointerdown', armAudio, true);
        document.addEventListener('keydown', armAudio, true);

        async function autoFollow(st) {
            if (!armed || !isRemoteClient || !joinsServer() || browserRunning || followIntent || joining) return;
            if (armedRunId === undefined) { armedRunId = st.run_id; return; }
            if (!st.running || st.run_id === armedRunId || st.run_id === leftRunId) return;
            followIntent = true;
            followSig = '';
            resetClockSync();
            await followTick(st);
            if (audioCtx && audioCtx.state !== 'running') {
                showNote('The server started the timecode. Tap the screen to start the audio.');
                document.addEventListener('pointerdown', () => { if (audioCtx) audioCtx.resume(); }, { once: true });
            }
        }

        // The server's own window, with its audio on "This device", plays the timecode when another
        // device starts it, as it does when it is started here. A window that the browser does not let
        // start audio by itself plays as soon as it is clicked.
        async function autoPlayHere(st) {
            if (isRemoteClient || browserRunning || followIntent || followingServer || joining || startingLocal) return;
            if (!st.running || st.audio_device !== 'browser' || localRunId === st.run_id) return;
            if (document.getElementById('audio_device').value !== 'browser') return;
            localRunId = st.run_id;
            await joinServer(st);
            followingServer = false;
            controlJoined = false;
            if (audioCtx && audioCtx.state !== 'running') {
                showNote('Another device started the timecode. Click this window to start the audio.');
                document.addEventListener('pointerdown', () => { if (audioCtx) audioCtx.resume(); }, { once: true });
            }
        }

        // Follow and Control: Start is the server's Start. A generator that is already running is
        // joined, never restarted.
        async function startServerForControl() {
            try {
                const cur = await (await fetch('/api/status', { cache: 'no-store' })).json();
                if (cur.running) return true;
                const res = await fetch('/api/start', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                                                        body: JSON.stringify(sharedStartData()) });
                const result = await res.json();
                if (res.ok) return true;
                alert(result.error || 'Could not start the generator');
            } catch (err) {
                alert('Could not reach the server.');
            }
            discardPrimedAudio();
            return false;
        }

        async function startOwnGenerator(data) {
            stopBrowserAudio(true);
            followingServer = false;
            holdDisplay = false;
            data.solo = true;
            try {
                resetClockSync(deviceClockQuery(data));
                await calibrateClock(6);
                if (!clockInfo) throw new Error('Could not reach the server for the time.');
                if (data.time_source === 'ntp' && data.ntp_max_stratum && !clockInfo.ok) {
                    throw new Error((clockInfo.note || 'The NTP server gave no reply within the stratum limit')
                        + '. Choose another server, or set NTP Stratum to Any.');
                }
                await startBrowserAudio(data);
                startClockSync();
                soloRunning = true;
            } catch (err) {
                soloRunning = false;
                stopBrowserAudio();
                alert(err.message);
            }
            if (lastStatus) updateStateUI(lastStatus);
        }

        async function startGenerator(opts) {
            const restart = !!(opts && opts.restart);   // Save and Apply restarts; the Start button never does
            if (!restart) {
                // Already running (here or on another device), or already following: Start does nothing.
                // Only Stop ends the timecode.
                if (browserRunning || followIntent) return;
                if (!ownGenerator()) try {
                    const cur = await (await fetch('/api/status', { cache: 'no-store' })).json();
                    // A device that follows the server may join a running generator; any other Start does nothing
                    if (cur.running && !joinsServer()) { updateStateUI(cur); return; }
                } catch (err) {}
            }
            if (document.getElementById('audio_device').value === 'browser' &&
                !(audioCtx && audioCtx.state === 'running')) primeAudio();
            else discardPrimedAudio();
            const data = readConfig();
            if (restart) data.restart = true;

            if (!restart && joinsServer()) {
                // Follow the server: join its generator now, or as soon as it starts, and keep
                // following through stops and restarts until Stop is pressed on this device.
                // Follow and Control starts the server's generator first, when it is not running.
                if (controlsServer() && !(await startServerForControl())) return;
                stopBrowserAudio();
                adoptPrimedAudio();
                followIntent = true;
                followSig = '';
                resetClockSync();
                try {
                    const st = await (await fetch('/api/status', { cache: 'no-store' })).json();
                    await followTick(st);
                    updateStateUI(st);
                } catch (err) {}
                return;
            }
            followIntent = false;
            if (data.audio_device === 'browser' && ownGenerator()) return startOwnGenerator(data);
            soloRunning = false;
            followingServer = false;
            holdDisplay = false;
            stopBrowserAudio(true);

            startingLocal = true;
            let res, result;
            try {
                res = await fetch('/api/start', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(data)
                });
                result = await res.json();
                if (res.ok && data.audio_device === 'browser') localRunId = result.run_id;
            } finally {
                startingLocal = false;
            }

            if (!res.ok) {
                discardPrimedAudio();
                alert(result.error || 'Could not start the generator');
                return;
            }

            if (data.audio_device === 'browser') {
                try {
                    resetClockSync();
                    localRunId = result.run_id;
                    await calibrateClock(6);
                    await startBrowserAudio(data);
                    // Keep following the server's NTP clock for as long as it runs
                    startClockSync();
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
            stopBrowserAudio(joinsServer());     // a device that follows keeps its audio ready for the next run
            if (controlsServer()) {    // Follow and Control: Stop is the server's Stop
                followIntent = false;
                followingServer = false;
                controlJoined = false;
                const tc = wasPlaying ? document.getElementById('tcDisplay').textContent : null;
                const res = await fetch('/api/stop', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                                                        body: JSON.stringify({ timecode: tc }) });
                updateStateUI(await res.json());
                return;
            }
            if (followIntent || followingServer) {
                // This device only follows: stopping it leaves the server's generator running
                if (lastStatus) leftRunId = lastStatus.run_id;
                followIntent = false;
                followingServer = false;
                holdDisplay = true;     // keep the last timecode on screen while the server runs on
                updateStateUI(await (await fetch('/api/status', { cache: 'no-store' })).json());
                return;
            }
            if (ownGenerator()) {      // stops this device only; the server's generator is left alone
                soloRunning = false;
                if (lastStatus) updateStateUI(lastStatus);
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
            // Only the server computer's own window ends the generator when it closes
            if (!isRemoteClient && !followingServer && !followIntent) navigator.sendBeacon('/api/stop');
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
            document.getElementById('startBtn').textContent = joinsServer() ? 'Start' : 'Start Generator';
            // A device that only follows the server uses the server's timecode settings, so the Timecode
            // settings and the Reset button have no meaning for it. One that also controls the server
            // shows and changes them.
            document.getElementById('timecodeSection').hidden = followsServer();
            if (lastStatus) updateResetButton(lastStatus);
        }

        function updateStateUI(st) {
            updateStartLabel();
            const badge = document.getElementById('statusBadge');
            const own = ownGenerator();
            const active = browserRunning || (!own && st.running);
            document.querySelector('.logo').classList.toggle('logo-on', !!active);
            document.getElementById('startBtn').disabled = !!(browserRunning || followIntent || (!own && st.running && !joinsServer()));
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
            const sign = (v, digits) => (v >= 0 ? '+' : '−') + Math.abs(v).toFixed(digits);
            const dv = ltcPhase();
            if (dv) {
                text = (followingServer ? 'Following server · ' : '') +
                    `Phase ${sign(dv.error * 1000, 1)} ms · rate ${sign(dv.slew * 1e6, 0)} ppm`;
            } else if (followIntent) {
                text = 'Following server · waiting for it to start';
            } else if (!ownGenerator() && st.running && st.audio_device !== 'browser') {
                text = `Phase ${sign(st.phase_error_ms, 1)} ms · rate ${sign(st.slew_ppm, 0)} ppm`;
            }
            // The NTP state shown belongs to whichever generator this screen is showing
            const own = ownGenerator();
            const usesNtp = own ? savedGen.time_source === 'ntp' : st.time_source === 'ntp';
            const ntp = own ? clockInfo : { ok: st.ntp_ok, stratum: st.ntp_stratum, note: st.ntp_note };
            if (text && usesNtp && ntp) {
                if (ntp.ok === false) {
                    text += ' · ' + (ntp.note || 'NTP unreachable') + ', holding last offset';
                } else if (ntp.stratum) {
                    text += ' · NTP stratum ' + ntp.stratum;
                }
            }
            // The line keeps its space when empty, so the layout does not jump when it appears
            const shown = text || ' ';
            if (el.textContent !== shown) el.textContent = shown;
        }

        // The window shows the timecode the server holds: the running value, and after Stop the
        // value where it stopped. In Manual Start Time, Reset (or Save and Apply while stopped)
        // sets it back to the start time.
        function startTimecodeText() {
            const gen = activeGen();
            let text = normalizeTimecode(gen.manual_start);
            const f = parseFloat(gen.fps);
            if (gen.drop_frame === 'true' && Math.abs(f - 29.97) < 0.01) {
                text = text.replace(/:(\d\d)$/, ';$1');
            }
            return text;
        }

        async function postTimecode(text) {
            if (!ownGenerator()) try {
                await fetch('/api/timecode', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                                               body: JSON.stringify({ timecode: text }) });
            } catch (e) {}
            document.getElementById('tcDisplay').textContent = text;
        }

        async function resetTimecode() {
            if (activeGen().time_source === 'manual') await postTimecode(startTimecodeText());
        }

        // A generator that this device only watches (it is not playing it) reports its timecode with each
        // status reading, four times a second. The display counts on between readings, so it moves at
        // the frame rate instead of in steps.
        let shownAnchor = null;

        function anchorDisplay(st, readAt) {
            shownAnchor = null;
            if (!st || !st.running || holdDisplay || browserRunning || ownGenerator()) return false;
            try {
                const nominal = Math.round(st.fps), rfps = realFps(st.fps);
                const drop = !!st.drop_frame && nominal === 30 && Math.abs(rfps - 30) > 1e-9;
                const frame = timecodeToFrame(st.current_timecode, nominal, drop) + 0.5;
                const old = lastAnchor;
                // Keep the running count unless the reading disagrees with it by more than a frame and a half
                if (old && old.runId === st.run_id && old.rfps === rfps && old.drop === drop
                        && Math.abs(old.frame + (readAt - old.at) / 1000 * rfps - frame) <= 1.5) {
                    shownAnchor = old;
                } else {
                    shownAnchor = lastAnchor = { runId: st.run_id, frame, at: readAt, rfps, nominal, drop };
                }
                return true;
            } catch (e) {
                return false;
            }
        }
        let lastAnchor = null;

        function renderAnchored() {
            if (shownAnchor && (browserRunning || ownGenerator())) shownAnchor = null;
            if (shownAnchor) {
                const a = shownAnchor;
                const n = Math.floor(a.frame + (performance.now() - a.at) / 1000 * a.rfps);
                const p2 = (v) => String(v).padStart(2, '0');
                const [h, m, sec, fr] = frameToTimecode(n, a.nominal, a.drop);
                const text = `${p2(h)}:${p2(m)}:${p2(sec)}${a.drop ? ';' : ':'}${p2(fr)}`;
                const el = document.getElementById('tcDisplay');
                if (el.textContent !== text) el.textContent = text;
            }
            requestAnimationFrame(renderAnchored);
        }
        requestAnimationFrame(renderAnchored);

        function showIdleTimecode(st) {
            if (holdDisplay && st && st.running) return;
            holdDisplay = false;
            if (st && st.current_timecode) document.getElementById('tcDisplay').textContent = st.current_timecode;
        }

        // Reset is offered while stopped in Manual Start Time
        function updateResetButton(st) {
            const idle = !!st && (ownGenerator() || !st.running) && !browserRunning && !followIntent;
            document.getElementById('resetTcBtn').hidden = !(idle && activeGen().time_source === 'manual' && !followsServer());
        }

        async function pollStatus() {
            try {
                const sentAt = performance.now();
                const res = await fetch('/api/status');
                const st = await res.json();
                const readAt = (sentAt + performance.now()) / 2;
                if (followIntent) await followTick(st);
                if (controlsServer() && followIntent && controlJoined && !st.running) {
                    // The server was stopped (here, or from another device): this device stops with it
                    followIntent = false;
                    followingServer = false;
                    controlJoined = false;
                    stopBrowserAudio(true);      // keeps the audio ready for the next run
                }
                await obeyRemoteChange(st);
                await autoPlayHere(st);
                await autoFollow(st);
                adoptSharedConfig(st);
                if (!isRemoteClient && !st.host_config && !publishing) publishHostConfig();
                lastStatus = st;
                updateSummary();
                updateStateUI(st);
                if (!browserRunning && !ownGenerator() && !anchorDisplay(st, readAt)) showIdleTimecode(st);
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
        // Follow and Control shows the server's settings, which are kept apart from this device's own
        let sharedGen = Object.assign({}, GEN_DEFAULTS);
        let sharedOffset = 0;
        let sharedAudio = 'browser';
        let seenRev = -1;        // the last shared-settings revision this window has loaded or posted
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
            let text, hidden = false;
            if (followsServer()) {
                // This device uses the server's settings: show the server's frame rate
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
                text = src.options[src.selectedIndex].text + '  ·  ' + fps + ' fps';
                if (parseFloat(fps) === 29.97) {
                    text += document.getElementById('drop_frame').value === 'true' ? ' DF' : ' NDF';
                }
            }
            const shown = text || ' ';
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
                if (!/^\d{1,2}[:;.]\d{2}[:;.]\d{2}[:;.]\d{2}$/.test(v.manual_start.trim())) {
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
            if (controlsServer()) {
                sharedGen = v;           // the server's settings, not this device's own
            } else {
                savedGen = v;
                try { localStorage.setItem(GEN_KEY, JSON.stringify(savedGen)); } catch (e) {}
            }
            saveSettings();
            showTab('gen');
            publishHostConfig();

            if (controlsServer()) {    // Follow and Control: the server takes the settings, running or not
                await postConfig(configBody(v, sharedOffset, sharedAudio));
                let st = null;
                try { st = await (await fetch('/api/status', { cache: 'no-store' })).json(); } catch (e) {}
                if (st && st.running) {
                    const data = sharedStartData();
                    data.restart = true;
                    const res = await fetch('/api/start', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                                                            body: JSON.stringify(data) });
                    const result = await res.json();
                    if (!res.ok) { alert(result.error || 'Could not apply the settings'); return; }
                    updateStateUI(result);
                } else if (v.time_source === 'manual') {
                    await postTimecode(startTimecodeText());
                }
                showNote('Settings saved and applied to the server.');
                return;
            }

            if (ownGenerator()) {      // this device's own generator: the server is not involved
                if (browserRunning) await startGenerator({ restart: true });
                else if (v.time_source === 'manual') await postTimecode(startTimecodeText());
                showNote('Settings saved and applied to this device.');
                return;
            }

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
                writeGenFields(activeGen());
                updateSummary();
            }
            const panels = { gen: 'configForm', settings: 'panelSettings', connect: 'panelConnect' };
            const buttons = { gen: 'tabGenBtn', settings: 'tabSetBtn', connect: 'tabConnBtn' };
            Object.keys(panels).forEach(k => {
                const el = document.getElementById(panels[k]);
                el.classList.toggle('tab-off', k !== name);
                el.inert = (k !== name);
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

        const SCHEME_KEY = 'nava_tc_scheme';
        document.getElementById('scheme_select').addEventListener('change', (e) => {
            try { localStorage.setItem(SCHEME_KEY, e.target.value); } catch (err) {}
            renderConnect();
        });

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
            // Secure address whenever the server offers one, unless plain HTTP was picked
            const httpsPort = netInfo.https_port;
            let scheme = 'http';
            document.getElementById('schemeGroup').hidden = !httpsPort || isRemoteClient;
            if (httpsPort) {
                try { scheme = localStorage.getItem(SCHEME_KEY) === 'http' ? 'http' : 'https'; } catch (e) { scheme = 'https'; }
                document.getElementById('scheme_select').value = scheme;
            }
            const port = scheme === 'https' ? httpsPort : netInfo.port;
            // Your own certificate is usually for a name, not an address
            const host = scheme === 'https' ? (current.https_host || current.ip) : current.ip;
            const address = scheme + '://' + host + ':' + port;
            netInfo.choices.forEach(c => {
                const opt = document.createElement('option');
                opt.value = c.ip;
                opt.textContent = (c.name ? c.name + ' – ' : '') + c.ip
                    + (c.vpn ? ' (' + c.vpn + ', remote access)' : c.default ? ' (default)' : c.linklocal ? ' (no network)' : '');
                sel.appendChild(opt);
            });
            sel.value = current.ip;
            sel.disabled = netInfo.choices.length < 2;
            urlEl.textContent = address;
            const certLine = document.getElementById('certLine');
            certLine.hidden = !(httpsPort && scheme === 'https') || isRemoteClient;
            const certHelp = netInfo.https_custom
                ? 'Using your own certificate.'
                : 'The other device warns once: choose to continue. To stop the warning, install https://' + current.ip + ':' + httpsPort + '/ca.crt on it.';
            certLine.textContent = httpsPort
                ? ((netInfo.https_note ? netInfo.https_note + ' ' : '') + certHelp)
                : (netInfo.https_note || '');
            if (!httpsPort && netInfo.https_note) certLine.hidden = isRemoteClient;
            copyBtn.hidden = false;
            const tsLine = document.getElementById('tsLine');
            tsLine.hidden = !current.dns_name || (scheme === 'https' && netInfo.https_custom);
            tsLine.textContent = current.dns_name ? 'Or by name: ' + scheme + '://' + current.dns_name + ':' + port : '';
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
                img.src = '/api/qr?ip=' + encodeURIComponent(current.ip) + '&scheme=' + scheme + '&t=' + Date.now();
                hint.textContent = current.vpn
                    ? 'Remote access: the other device needs ' + current.vpn + (current.vpn === 'Tailscale' ? ' running and signed in to the same account' : ' running and joined to the same network') + '. Then scan this code or open the address, from any network. The access token is still required, and the QR code carries it.'
                    : 'Scan with the iPhone or Android camera. The other device must be on the same network as this adapter. Other devices need the access token, which the QR code carries. Use a network you trust.';
            }
            // With your own certificate the address may not be this adapter's, so say what it needs
            if (netInfo.https_custom && scheme === 'https' && host !== current.ip && !netInfo.local_only) {
                hint.textContent = 'This address comes from your certificate and must lead to this computer. For a public address, forward TCP port ' + port + ' on your router to ' + current.ip + '. Other devices still need the access token.';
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
            // Following and controlling the server is for other devices; the server's own window has no use for it
            if (!isRemoteClient) sel.querySelector('option[value="control"]').remove();
            const valid = isRemoteClient ? ['follow', 'own', 'control'] : ['follow', 'own'];
            sel.value = valid.includes(saved) ? saved : (isRemoteClient ? 'follow' : 'own');
            writeGenFields(activeGen());
            const refresh = () => {
                const browser = document.getElementById('audio_device').value === 'browser';
                document.getElementById('followField').style.display = browser ? '' : 'none';
                updateStartLabel();
                updateSummary();
                if (lastStatus) updateStateUI(lastStatus);
            };
            sel.addEventListener('change', () => {
                try { localStorage.setItem(FOLLOW_KEY, sel.value); } catch (e) {}
                writeGenFields(activeGen());     // this device's own settings, or the server's
                armAudio();
                updateStartLabel();
                updateSummary();
                if (lastStatus) updateStateUI(lastStatus);
            });
            document.getElementById('audio_device').addEventListener('change', () => {
                refresh();
                publishHostConfig();     // the server's window shares where its own audio goes
            });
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
            document.querySelectorAll('#textSeg .seg-btn').forEach(b => {
                b.setAttribute('aria-pressed', b.dataset.text === uiSettings.text ? 'true' : 'false');
            });
            document.querySelectorAll('#themeGrid .theme-card').forEach(b => {
                b.setAttribute('aria-pressed', b.dataset.theme === uiSettings.theme ? 'true' : 'false');
            });
            document.querySelectorAll('#layoutSeg .seg-btn').forEach(b => {
                b.setAttribute('aria-pressed', b.dataset.layout === uiSettings.layout ? 'true' : 'false');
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
            document.querySelectorAll('#textSeg .seg-btn').forEach(b => {
                b.addEventListener('click', () => changeSettings({ text: b.dataset.text }));
            });
            document.querySelectorAll('#layoutSeg .seg-btn').forEach(b => {
                b.addEventListener('click', () => { redecide = true; changeSettings({ layout: b.dataset.layout }); });
            });
            document.getElementById('layoutGroup').hidden = IS_IOS;   // an iPhone or iPad follows the browser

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
                changeSettings(DEFAULT_SETTINGS);      // text size and theme preview and save immediately
            });
            document.getElementById('saveApplyBtn').addEventListener('click', saveAndApply);
            refreshSettingsUI();
        }

        loadGenSettings();

        // The time offset is remembered on this device (it is not part of Save and Apply in Settings)
        const OFFSET_KEY = 'nava_tc_offset';
        (function () {
            const el = document.getElementById('offset_seconds');
            try {
                const saved = localStorage.getItem(OFFSET_KEY);
                if (saved !== null && isFinite(parseFloat(saved))) el.value = saved;
            } catch (e) {}
            el.addEventListener('change', () => {
                try { localStorage.setItem(OFFSET_KEY, el.value); } catch (e) {}
                publishHostConfig();
            });
        })();
        updateSummary();
        initSettingsUI();
        initConnectUI();
        initFollowUI();
        document.getElementById('manual_start').addEventListener('change', (e) => {
            e.target.value = normalizeTimecode(e.target.value);
        });
        fitToWindow();
        loadDevices();
        // Load the Connect tab now, so its size is known before the layout is chosen
        if (isRemoteClient) {
            // Another device only plays the timecode: the network and access details belong to the server computer
            document.getElementById('tabConnBtn').hidden = true;
            document.getElementById('panelConnect').hidden = true;
        } else {
            loadNetwork().then(() => { redecide = true; scheduleFit(); });
        }
        // A fresh server in Manual Start Time: show the saved start time, not 00:00:00:00
        fetch('/api/status', { cache: 'no-store' }).then(r => r.json()).then(st => {
            if (savedGen.time_source === 'manual'
                    && (ownGenerator() || (!isRemoteClient && !st.running && st.current_timecode === '00:00:00:00'))) {
                postTimecode(startTimecodeText());
            }
        }).catch(() => {});
        setInterval(pollStatus, 250);
    