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

            // The scale is a function of the window, the Layout and the Interface Size, nothing else.
            // Opening a tab, changing the time source or any other change of content never refits,
            // so the size cannot drift from one tab to the next.
            const appliedKey = [width, height, choice, uiSettings.size, minFont].join('|');
            if (!decide && appliedKey === lastAppliedKey) return;

            const fits = (px) => {
                root.style.fontSize = px + 'px';
                const style = getComputedStyle(document.body);
                const needed = box.offsetHeight + parseFloat(style.paddingTop) + parseFloat(style.paddingBottom);
                return needed <= height && root.scrollWidth <= width;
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
            if (!best) { redecide = true; fitToWindow(); return; }
            // Small window: text would be tiny, so give the Generator tab the room instead
            const SMALL = window.matchMedia('(pointer: coarse)').matches ? 14 : 13;
            if (best.size < SMALL) {
                const alt = pick(true);
                if (alt && (alt.size > best.size * 1.1 || !best.ok)) best = alt; else best = pick(false) || best;
            }
            box.classList.toggle('compact-panels', !!best.compact);
            currentWide = best.wide;

            box.classList.toggle('wide-layout', best.wide);
            // Interface Size is a fraction of the best fit
            const scaled = best.size * (Number(uiSettings.size) / 100);
            let px = Math.max(minFont, scaled);
            // Check the result for real: a scroll bar that appeared, or a font that measured differently,
            // must not leave the card running off the window
            for (let guard = 0; guard < 20 && px > minFont && !fits(px); guard++) px = Math.max(minFont, px * 0.97);
            root.style.fontSize = px + 'px';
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
            if (/^\d+$/.test(t)) {
                if (t.length > 8) return t;
                t = t.padStart(8, '0');
                return t.match(/../g).join(':');
            }
            const parts = t.split(/[:;.]/);
            if (parts.length === 4 && parts.every(p => /^\d{1,2}$/.test(p))) {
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
                const src = 'const JAM_THRESHOLD = 0.5, MAX_SLEW = 300e-6, LOOP_KP = 0.01, LOOP_KI = 2e-5, ERR_FILTER = 60;\n' +
                    'let ltcLevel = 1.0;\n' +
                    FrameDiscipline.toString() + '\n' + realFps.toString() + '\n' +
                    frameToTimecode.toString() + '\n' + encodeSmpteFrame.toString() + '\n' +
                    '(' + ltcProcessorBody.toString() + ')();\n';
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
            const following = followsServer();
            document.getElementById('startBtn').textContent = following ? 'Start' : 'Start Generator';
            // A device that follows the server uses the server's timecode settings, so the Timecode
            // settings and the Reset button have no meaning for it
            document.getElementById('timecodeSection').hidden = following;
            if (lastStatus) updateResetButton(lastStatus);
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
            const sign = (v, digits) => (v >= 0 ? '+' : '−') + Math.abs(v).toFixed(digits);
            if (browserRunning && (workletNode || disc)) {
                const dv = workletNode ? workletInfo : disc;
                text = (followingServer ? 'Following server · ' : '') +
                    `Phase ${sign(dv.error * 1000, 1)} ms · rate ${sign(dv.slew * 1e6, 0)} ppm`;
            } else if (followIntent) {
                text = 'Following server · waiting for it to start';
            } else if (st.running && st.audio_device !== 'browser') {
                text = `Phase ${sign(st.phase_error_ms, 1)} ms · rate ${sign(st.slew_ppm, 0)} ppm`;
            }
            if (text && st.time_source === 'ntp') {
                if (st.ntp_ok === false) {
                    text += ' · ' + (st.ntp_note || 'NTP unreachable') + ', holding last offset';
                } else if (st.ntp_stratum) {
                    text += ' · NTP stratum ' + st.ntp_stratum;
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
            let text = normalizeTimecode(savedGen.manual_start);
            const f = parseFloat(savedGen.fps);
            if (savedGen.drop_frame === 'true' && Math.abs(f - 29.97) < 0.01) {
                text = text.replace(/:(\d\d)$/, ';$1');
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
            document.getElementById('resetTcBtn').hidden = !(idle && savedGen.time_source === 'manual' && !followsServer());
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
                opt.textContent = (c.name ? c.name + ' – ' : '') + c.ip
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
            document.querySelectorAll('#sizeSeg .seg-btn').forEach(b => {
                b.addEventListener('click', () => changeSettings({ size: b.dataset.size }));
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
                changeSettings(DEFAULT_SETTINGS);      // size and theme preview and save immediately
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
            el.addEventListener('change', () => { try { localStorage.setItem(OFFSET_KEY, el.value); } catch (e) {} });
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
            if (!st.running && savedGen.time_source === 'manual' && st.current_timecode === '00:00:00:00') {
                postTimecode(startTimecodeText());
            }
        }).catch(() => {});
        setInterval(pollStatus, 250);
    