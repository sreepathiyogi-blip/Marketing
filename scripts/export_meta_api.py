/* ════════════════════════════════════════════════════════════════════════════
   DROP-IN REPLACEMENT for `async function loadAds() { ... }` in index.html
   Paste this over the whole old loadAds function (it sits inside the big IIFE,
   so it can use Utils, UI, State, DOM, etc.).

   Reads  ./data/ads_daily.json  and  ./data/ads.json  (written daily by the GitHub Action,
   from the Meta API or from Snowflake - same format)
   and does the date-range / compare-to-previous-period maths in the browser.
   No Meta token, no Meta API calls.
   ════════════════════════════════════════════════════════════════════════════ */

const DATA_BASE = './data/';
const LIVE_WINDOW_DAYS = 3;            // an ad counts as "Active" if status=ACTIVE AND it spent in the last N days
let _jsonCache = null;

async function fetchDataFiles(force) {
    if (_jsonCache && !force) return _jsonCache;
    const bust = force ? `?_=${Date.now()}` : '';
    const opts = { cache: force ? 'no-store' : 'default' };
    const get = async (file) => {
        const r = await fetch(DATA_BASE + file + bust, opts);
        if (!r.ok) throw new Error(`${file}: HTTP ${r.status} (has the GitHub Action run yet?)`);
        return r.json();
    };
    const [daily, meta] = await Promise.all([get('ads_daily.json'), get('ads.json')]);
    _jsonCache = { daily, ads: meta.ads || {} };
    return _jsonCache;
}

// rows: [ad_id, date, spend, imp, clicks, reach, purchases, rev, lpv, atc, ci, v3, tp, p100]
function aggregateRows(rows, since, until) {
    const out = new Map();
    for (let i = 0; i < rows.length; i++) {
        const r = rows[i];
        const day = r[1];
        if (day < since || day > until) continue;
        let a = out.get(r[0]);
        if (!a) {
            a = { spend: 0, imp: 0, clicks: 0, reach: 0, purchases: 0, rev: 0, lpv: 0, atc: 0, ci: 0, v3: 0, tp: 0, p100: 0 };
            out.set(r[0], a);
        }
        a.spend += r[2]; a.imp += r[3]; a.clicks += r[4]; a.reach += r[5];
        a.purchases += r[6]; a.rev += r[7]; a.lpv += r[8]; a.atc += r[9]; a.ci += r[10]; a.v3 += r[11];
        a.tp += r[12] || 0; a.p100 += r[13] || 0;   // thruplays / 100% views (absent in older files)
    }
    return out;
}

// same field names as the old deriveMetrics() so the rest of the dashboard keeps working
function metricsFromAgg(a) {
    const { spend, imp, clicks, reach, purchases, rev, lpv, atc, ci, v3, tp, p100 } = a;
    return {
        spend, rev, imp, clicks, reach, purchases, lpv, atc, ci,
        roas: spend > 0 ? rev / spend : 0,
        ctr: imp > 0 ? (clicks / imp) * 100 : 0,
        cpc: clicks > 0 ? spend / clicks : 0,
        cpm: imp > 0 ? (spend * 1000) / imp : 0,
        cpp: purchases > 0 ? spend / purchases : 0,
        v3sec: v3,
        thruplay: tp, p100,
        hookRate: imp > 0 ? (v3 / imp) * 100 : 0,
        holdRate: imp > 0 ? (tp / imp) * 100 : 0,
        completionRate: imp > 0 ? (p100 / imp) * 100 : 0,
        lc2lpv: clicks > 0 ? (lpv / clicks) * 100 : 0,
        lpv2atc: lpv > 0 ? (atc / lpv) * 100 : 0,
        atc2ci: atc > 0 ? (ci / atc) * 100 : 0,
        ci2order: ci > 0 ? (purchases / ci) * 100 : 0,
        // APPROXIMATE: reach is stored per day, so summing it over a range overcounts people
        // and this under-states true frequency for multi-day ranges.
        frequency: reach > 0 ? imp / reach : 0
    };
}

function shiftDate(iso, days) {
    const d = new Date(iso + 'T00:00:00Z');
    d.setUTCDate(d.getUTCDate() + days);
    return d.toISOString().split('T')[0];
}

async function loadAds(force) {
    force = force === true;                         // button handlers pass an Event; ignore it
    memoryStorage.setItem(CONFIG.STORAGE_KEYS.PERMAPS, DOM.get('manualPermaps')?.value || '');
    memoryStorage.setItem(CONFIG.STORAGE_KEYS.COMPETITORS, DOM.get('competitorBrands')?.value || '');
    State.manualMap = parseManualPermaps();
    if (!State.permalinkBase || !Object.keys(State.permalinkBase).length) {
        try { await loadPermalinkBase(); } catch (e) { }   // optional fallback file
    }

    UI.setStatus('Loading...', 'loading');
    DOM.get('loadBtn').disabled = true;
    DOM.get('content').innerHTML = `<div style="padding:60px 20px;text-align:center"><div style="opacity:.3">⏳ Loading ads...</div></div>`;
    State.ads = []; State.filtered = []; State.products.clear(); State.accounts.clear();

    const accounts = DOM.get('accountIds').value.split(/[\n,]/).map(s => s.trim()).filter(Boolean)
        .map(a => (a.startsWith('act_') ? a : 'act_' + a));
    memoryStorage.setItem(CONFIG.STORAGE_KEYS.ACCOUNTS, DOM.get('accountIds').value);
    DOM.get('accInput').value = accounts.join(', ');

    const since = DOM.get('since').value;
    const until = DOM.get('until').value;
    const statusFilter = DOM.get('adStatus').value;           // ACTIVE | PAUSED | ''
    const compareEnabled = !!DOM.get('compareToggle')?.checked;
    memoryStorage.setItem(CONFIG.STORAGE_KEYS.COMPARE, compareEnabled ? '1' : '0');

    let prevSince = '', prevUntil = '';
    if (compareEnabled && since && until) {
        const lengthDays = Math.round((new Date(until) - new Date(since)) / 86400000) + 1;
        prevUntil = shiftDate(since, -1);
        prevSince = shiftDate(prevUntil, -(lengthDays - 1));
    }
    State.compareEnabled = compareEnabled;
    State.prevRange = compareEnabled ? { since: prevSince, until: prevUntil } : null;

    try {
        const { daily, ads: adMeta } = await fetchDataFiles(force);

        const cur = aggregateRows(daily.rows, since, until);
        const prev = compareEnabled ? aggregateRows(daily.rows, prevSince, prevUntil) : new Map();
        const liveCutoff = shiftDate(daily.until, -LIVE_WINDOW_DAYS);
        const accountSet = new Set(accounts);
        const manual = State.manualMap || {};

        if (compareEnabled && prevSince < daily.since) {
            console.warn(`Previous period starts ${prevSince}, but data only goes back to ${daily.since}.`);
        }

        cur.forEach((agg, adId) => {
            const rec = adMeta[adId] || {};
            const account = rec.acc || '';
            if (accountSet.size && !accountSet.has(account)) return;

            const isLive = rec.st === 'ACTIVE' && (rec.last || '') >= liveCutoff;
            if (statusFilter === 'ACTIVE' && !isLive) return;
            if (statusFilter === 'PAUSED' && rec.st !== 'PAUSED') return;

            const name = rec.n || adId;
            const product = Utils.getProduct(name);
            State.products.add(product);
            State.accounts.add(account);

            const postUrl = Utils.constructPermalink(rec.story || '');
            let permalink = manual[adId] || manual[name] || rec.ig || (State.permalinkBase && State.permalinkBase[adId]) || postUrl || '';
            const platform = /instagram\.com/i.test(permalink) ? 'Instagram' : 'Facebook';
            const igShortcode = platform === 'Instagram' ? (extractIgShortcodeFromUrl(permalink) || '') : '';

            const metrics = metricsFromAgg(agg);
            const prevAgg = prev.get(adId);

            State.ads.push({
                id: adId, name, account,
                status: isLive ? 'ACTIVE' : (rec.st === 'ACTIVE' ? 'ACTIVE (no spend)' : (rec.st || 'UNKNOWN')),
                creative: { image_url: rec.img || '', object_story_id: rec.story || '', video_id: rec.vid || '' },
                product, postUrl, permalink, platform, igShortcode,
                bestLink: permalink || postUrl,
                imageUrl: rec.img || '',
                ...metrics,
                isReel: platform === 'Instagram' || /reel/i.test(name),
                prev: prevAgg ? metricsFromAgg(prevAgg) : null
            });
        });

        const asOf = daily.generated_at
            ? new Date(daily.generated_at).toLocaleString('en-IN', { timeZone: 'Asia/Kolkata', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' })
            : '';
        UI.setStatus(`${State.ads.length} ads${asOf ? ' • data as of ' + asOf + ' IST' : ''}`);
        State.filtered = State.ads.slice();
        UI.renderTabs(); renderAccToggles(); UI.renderSummary(); sortAndRender();
        DOM.get('toolbar').style.display = 'flex';
        DOM.get('exportBtn').disabled = !State.ads.length;
        DOM.get('exportBtn').onclick = exportToExcel;
    } catch (error) {
        console.error('❌ Load error:', error);
        DOM.get('content').innerHTML = `<div style="padding:60px 20px;text-align:center;color:var(--danger)"><h3>Could not load data</h3><p style="margin-top:10px;color:var(--muted)">${Utils.escape(error.message || error)}</p><button onclick="window.AppController.load(true)" style="margin-top:20px;padding:10px 20px;background:var(--accent);border:0;border-radius:8px;color:#000;font-weight:800;cursor:pointer">Retry</button></div>`;
        UI.setStatus('Error', 'error');
    } finally {
        DOM.get('loadBtn').disabled = false;
    }
}
