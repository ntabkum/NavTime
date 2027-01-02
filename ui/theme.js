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
        const TEXT_SIZES = { small: 0.88, normal: 1, large: 1.14 };   // text only
        const SETTINGS_KEY = 'nava_tc_settings';
        const DEFAULT_SETTINGS = { text: 'normal', theme: 'midnight', layout: '' };   // layout: '' = not chosen yet
        // iPhone and iPad follow the browser: the layout is the orientation the browser is in
        const IS_IOS = /iPad|iPhone|iPod/.test(navigator.userAgent) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
        let uiSettings = Object.assign({}, DEFAULT_SETTINGS);
        try {
            const raw = localStorage.getItem(SETTINGS_KEY);
            if (raw) Object.assign(uiSettings, JSON.parse(raw));
        } catch (e) {}
        if (!TEXT_SIZES[uiSettings.text]) uiSettings.text = DEFAULT_SETTINGS.text;
        delete uiSettings.size;     // the old Interface Size: the interface now always scales itself
        if (!THEMES[uiSettings.theme]) uiSettings.theme = DEFAULT_SETTINGS.theme;
        if (!['portrait', 'landscape'].includes(uiSettings.layout)) uiSettings.layout = '';

        function applySettings() {
            document.documentElement.style.setProperty('--ts', TEXT_SIZES[uiSettings.text]);
            const root = document.documentElement;
            const theme = THEMES[uiSettings.theme];
            for (const key in theme.vars) root.style.setProperty('--' + key, theme.vars[key]);
            root.style.colorScheme = theme.scheme;
            const meta = document.querySelector('meta[name="theme-color"]');
            if (meta) meta.setAttribute('content', theme.vars['bg']);
        }

        function saveSettings() {
            try { localStorage.setItem(SETTINGS_KEY, JSON.stringify(uiSettings)); } catch (e) {}
        }

        applySettings();
    