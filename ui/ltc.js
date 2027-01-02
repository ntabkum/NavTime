// NavTime: timecode generator used by a browser that plays the LTC itself
// (this computer in "This device" audio, and every remote client).
// It holds the LTC encoder, the clock discipline, the audio output and the clock sync.
// It never reads or changes the page, so the user interface (app.js, index.html, style.css)
// can be edited without touching it. The server's own copy of the encoder and the clock
// discipline is in navtime_engine.py: a change to LTC behaviour has to be made in both.
//
// What app.js uses:
//   onLtcTimecode          set by the UI; receives each timecode as it is generated
//   primeAudio(), discardPrimedAudio(), adoptPrimedAudio()
//   startBrowserAudio(config, join), stopBrowserAudio(keepCtx), rejamAudio(t0)
//   calibrateClock(count), startClockSync(), resetClockSync(query), hasClockSync()
//   deviceClockQuery(config), clockInfo    for a device with its own settings (config.solo)
//   ltcPhase()             { error, slew } while this device is playing, otherwise null
//   browserRunning, audioCtx (read only)
//   realFps(), timecodeToFrame(), normalizeTimecode()

        let audioCtx = null;
        let scriptNode = null;
        let workletNode = null;     // the timecode is generated off the main thread, so page work cannot disturb it
        let audioRunId = 0;         // changes on every start and stop, so a slow start can notice it was cancelled
        let audioCfg = null;        // settings of the running browser audio, for periodic clock updates
        let workletInfo = { error: 0, slew: 0 };
        let browserRunning = false;
        let ntpFromClient = 0;      // true (NTP) time minus this device's clock, seconds
        let clockSamples = [];
        let clockQuery = '';        // '' = the server generator's clock, else this device's own time source
        let clockInfo = null;       // health of that source, from the last reading
        let lastRtt = 0;
        let clockTimer = null;
        let disc = null;            // FrameDiscipline for browser audio
        let reportTimer = null;      // the device playing the timecode reports it to the server
        let serverZoneSec = null;    // the server computer's UTC offset, from /api/clock
        let ltcLevel = 1.0;
        let frameBuffer = new Float32Array(0);
        let frameReadPos = 0;
        let manualStartSod = 0;
        let manualT0 = 0;

        let outputTimecode = '';       // the last timecode generated, reported to the server
        let onLtcTimecode = null;      // set by the UI

        function showOutputTimecode(text) {
            outputTimecode = text;
            if (onLtcTimecode) onLtcTimecode(text);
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
                    const res = await fetch('/api/clock' + clockQuery, { cache: 'no-store' });
                    const j = await res.json();
                    if (typeof j.utc_offset_s === 'number') serverZoneSec = j.utc_offset_s;
                    clockInfo = { ok: j.ntp_ok, stratum: j.ntp_stratum, note: j.ntp_note };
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
            outputTimecode = '';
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
                    if (!config.solo) fetch('/api/anchor', { method: 'POST', headers: { 'Content-Type': 'application/json' },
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
                        showOutputTimecode(m.tc);
                        workletInfo = { error: m.err, slew: m.slew };
                    }
                };
                workletNode.connect(audioCtx.destination);
                browserRunning = true;
                if (!join && !config.solo) {
                    reportTimer = setInterval(() => {
                        fetch('/api/report', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                            body: JSON.stringify({ timecode: outputTimecode }) }).catch(() => {});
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
                        showOutputTimecode(`${pad(h)}:${pad(m)}:${pad(s)}${sep}${pad(f)}`);

                        frameBuffer = encodeSmpteFrame(h, m, s, f, nominal, drop, disc.samplesForFrame());
                        frameReadPos = 0;
                    }
                    out[i] = frameBuffer[frameReadPos++];
                }
            };

            scriptNode.connect(audioCtx.destination);
            browserRunning = true;
            if (!join && !config.solo) {
                reportTimer = setInterval(() => {
                    fetch('/api/report', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ timecode: outputTimecode }) }).catch(() => {});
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

        // ---- Small interface for the user interface ----
        function adoptPrimedAudio() { audioCtx = primedCtx; primedCtx = null; }
        // query picks the time source: none for the server generator's clock
        function resetClockSync(query) { clockSamples = []; clockQuery = query || ''; clockInfo = null; }
        function deviceClockQuery(cfg) {
            return '?' + new URLSearchParams({ source: cfg.time_source, ntp_server: cfg.ntp_server,
                                               stratum: cfg.ntp_max_stratum, url: cfg.time_server_url });
        }
        function hasClockSync() { return clockSamples.length > 0; }
        // Keep following the server's clock for as long as the audio runs
        function startClockSync() { clockTimer = setInterval(() => calibrateClock(2), 10000); }
        function ltcPhase() {
            if (!browserRunning || !(workletNode || disc)) return null;
            return workletNode ? workletInfo : disc;
        }
