/* ======================================================================
   PharmaPod sensor dashboard
   The page only DISPLAYS: the ESP32 does the processing and sends one
   JSON sample per second over Server-Sent Events at /events.
   ====================================================================== */
const STEPS = ['IDLE', 'PRECHECK', 'DOSING', 'MIXING', 'CONDITIONING', 'IN_PROCESS_QC', 'FILLING', 'FINAL_QC', 'COMPLETE'];
const STEP_LABEL = {
  IDLE: 'Idle', PRECHECK: 'Pre-check', DOSING: 'Dosing', MIXING: 'Mixing', CONDITIONING: 'Conditioning',
  IN_PROCESS_QC: 'In-process QC', FILLING: 'Filling', FINAL_QC: 'Final QC', COMPLETE: 'Complete',
  FAULT_HOLD: 'Fault hold', RESET: 'Reset',
};
const ST = {
  OK:      { cls: 'good',     icon: '✓', label: 'Normal' },
  LOW:     { cls: 'serious',  icon: '▼', label: 'Low' },
  HIGH:    { cls: 'serious',  icon: '▲', label: 'High' },
  NO_DATA: { cls: 'critical', icon: '✕', label: 'No data' },
  TRIP:    { cls: 'critical', icon: '⚠', label: 'Tripped' },
  STANDBY: { cls: 'neutral',  icon: '–', label: 'Standby' },
  STALE:   { cls: 'neutral',  icon: '?', label: 'No update' },
};
const BAD = new Set(['LOW', 'HIGH', 'NO_DATA', 'TRIP']);
const SEV = { critical: { icon: '✕', label: 'Critical', rank: 2 }, serious: { icon: '!', label: 'Serious', rank: 1 } };
const CHECK_LABEL = {
  dose_accuracy: 'Dose accuracy (≤ 5% per feed)', temperature_band: 'Temperature band (21–25 °C)',
  tracer_cv: 'Tracer uniformity (CV ≤ 5%)', xanthan_visual: 'Xanthan dispersion (visual)',
  fill_volumes: 'Individual fill volumes (95–105 mL)', total_accepted_output: 'Total accepted output (≥ 400 mL)',
};
const RESULT_CHIP = { PASS: ['good', '✓', 'PASS'], FAIL: ['critical', '✕', 'FAIL'], NOT_EVALUATED: ['neutral', '–', 'NOT EVALUATED'], STOPPED: ['neutral', '■', 'STOPPED BY OPERATOR'] };
const MAX_SAMPLES = 20000;
const STALE_MS = 4000;

const S = {
  meta: [], byTag: {}, samples: [], events: [], lastTs: '', latest: null,
  alarms: [], active: {}, alarmSeq: 0,
  batches: {}, batchOrder: [], selBatch: null,
  lastMsgAt: 0, commsDown: false, everConnected: false,
  demo: null, tab: 'overview', selTag: 'TT-101', win: 600, alarmFilter: 'attention', showTable: false,
  lastProcState: 'IDLE', dirty: true,
};

/* ---------- small helpers ---------- */
const $ = (id) => document.getElementById(id);
function el(tag, props = {}, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v === undefined || v === null) continue;
    if (k === 'class') n.className = v;
    else if (k === 'text') n.textContent = v;
    else if (k.startsWith('on')) n.addEventListener(k.slice(2), v);
    else n.setAttribute(k, v);
  }
  for (const c of kids.flat()) if (c !== null && c !== undefined && c !== false) n.append(c.nodeType ? c : document.createTextNode(String(c)));
  return n;
}
const SVGNS = 'http://www.w3.org/2000/svg';
function sv(tag, attrs = {}) { const n = document.createElementNS(SVGNS, tag); for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v); return n; }
function fmt(meta, v) {
  if (v === null || v === undefined) return '—';
  if (meta.kind === 'trip') return v ? 'TRIPPED' : 'Normal';
  return Number(v).toFixed(meta.decimals);
}
const pad = (n) => String(n).padStart(2, '0');
const hms = (ms) => { const d = new Date(ms); return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`; };
const dateTime = (ms) => { const d = new Date(ms); return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hms(ms)}`; };
function chip(cls, icon, label) { return el('span', { class: `chip ${cls}` }, el('span', { 'aria-hidden': 'true', text: icon }), label); }
function statusChip(st) { const s = ST[st] || ST.STALE; return chip(s.cls, s.icon, s.label); }
function limitsText(m) {
  if (m.kind === 'trip') return 'Trip contact';
  if (m.lo == null && m.hi == null) return 'No alarm limit';
  if (m.lo == null) return `≤ ${m.hi} ${m.unit}`;
  if (m.hi == null) return `≥ ${m.lo} ${m.unit}`;
  return `${m.lo}–${m.hi} ${m.unit}`;
}
/* Fallback if a message ever arrives without a status: check limits here. */
function fallbackStatus(m, v) {
  if (v === null || v === undefined) return 'NO_DATA';
  if (m.kind === 'trip') return v ? 'TRIP' : 'OK';
  if (m.lo != null && v < m.lo) return 'LOW';
  if (m.hi != null && v > m.hi) return 'HIGH';
  return 'OK';
}

/* ---------- alarms ---------- */
function raiseAlarm(key, a, ms) {
  if (S.active[key]) clearAlarm(key, ms);
  Object.assign(a, { id: ++S.alarmSeq, key, raisedAt: ms, clearedAt: null, ackAt: null });
  S.alarms.unshift(a);
  if (S.alarms.length > 3000) S.alarms.length = 3000;
  S.active[key] = a;
}
function clearAlarm(key, ms) { const a = S.active[key]; if (a) { a.clearedAt = ms; delete S.active[key]; } }
const needsAttention = (a) => !a.clearedAt || !a.ackAt;
function ack(a) { if (!a.ackAt) a.ackAt = Date.now(); }
function alarmMessage(m, st, v) {
  const val = `${fmt(m, v)} ${m.unit}`.trim();
  if (st === 'HIGH') return `${m.name} high: ${val} (limit ${m.hi} ${m.unit})`;
  if (st === 'LOW') return `${m.name} low: ${val} (limit ${m.lo} ${m.unit})`;
  if (st === 'NO_DATA') return `${m.name}: no reading from sensor`;
  if (st === 'TRIP') return `${m.name}: TRIPPED`;
  return m.name;
}

/* ---------- incoming data ---------- */
function handle(msg) {
  if (!msg || msg.type !== 'sample' || !msg.ts) return;
  if (msg.ts <= S.lastTs) return;           // already have it (history replay after reconnect)
  S.lastTs = msg.ts;
  S.lastMsgAt = Date.now();
  S.everConnected = true;
  const ms = Date.parse(msg.ts);
  if (S.commsDown) { S.commsDown = false; clearAlarm('COMMS', ms); }

  const v = {}, st = {};
  for (const m of S.meta) {
    const c = msg.channels && msg.channels[m.tag];
    v[m.tag] = c ? c.v : null;
    st[m.tag] = c ? (c.st || fallbackStatus(m, c.v)) : 'NO_DATA';
  }
  const batchId = msg.batch ? msg.batch.id : '';
  S.samples.push({ ms, t: msg.t_s, state: msg.state, batch: batchId, scenario: msg.scenario || '', source: msg.source || 'MEASURED', v, st });
  if (S.samples.length > MAX_SAMPLES) S.samples.splice(0, S.samples.length - MAX_SAMPLES);

  for (const m of S.meta) {
    const s = st[m.tag], key = 'CH:' + m.tag, cur = S.active[key];
    if (BAD.has(s)) {
      if (!cur || cur.status !== s) raiseAlarm(key, {
        tag: m.tag, status: s, severity: (s === 'NO_DATA' || s === 'TRIP') ? 'critical' : 'serious',
        message: alarmMessage(m, s, v[m.tag]), value: v[m.tag] == null ? '' : `${fmt(m, v[m.tag])} ${m.unit}`.trim(),
        batch: batchId, state: msg.state,
      }, ms);
    } else if (cur) clearAlarm(key, ms);
  }
  for (const e of msg.events || []) {
    if (e.type === 'FAULT') raiseAlarm('CTRL', {
      tag: 'Controller', status: 'FAULT', severity: 'critical', message: `Batch stopped: ${e.message}`,
      value: '', batch: batchId, state: msg.state,
    }, ms);
  }
  if (S.active.CTRL && msg.state === 'IDLE') clearAlarm('CTRL', ms);

  if (msg.stopped_batch && S.batches[msg.stopped_batch]) {
    Object.assign(S.batches[msg.stopped_batch], { state: 'STOPPED', fault: 'Stopped by operator', final_result: S.batches[msg.stopped_batch].final_result || 'STOPPED', updated: ms });
  }
  if (msg.transition) S.events.push({ ms, batch: msg.stopped_batch || batchId, ...msg.transition });
  if (S.events.length > 5000) S.events.splice(0, S.events.length - 5000);

  if (msg.batch) {
    if (!S.batches[batchId]) { S.batchOrder.push(batchId); if (!S.selBatch || S.selBatch === S.batchOrder[S.batchOrder.length - 2]) S.selBatch = batchId; }
    S.batches[batchId] = { ...msg.batch, scenario: msg.scenario, state: msg.state, fault: msg.fault_reason, updated: ms };
  }
  if (msg.state === 'IDLE') S.lastProcState = 'IDLE';
  else if (STEPS.includes(msg.state)) S.lastProcState = msg.state;
  S.latest = msg;
  S.dirty = true;
}

function connect() {
  const es = new EventSource('events');
  es.onmessage = (ev) => { try { handle(JSON.parse(ev.data)); } catch (err) { console.warn('Bad message', err); } };
  es.onerror = () => { S.dirty = true; };
}

setInterval(() => {
  if (S.everConnected && !S.commsDown && Date.now() - S.lastMsgAt > STALE_MS) {
    S.commsDown = true;
    raiseAlarm('COMMS', { tag: 'ESP32', status: 'COMMS', severity: 'critical', message: 'No data from the ESP32 for more than 4 s (connection lost?)', value: '', batch: S.latest?.batch?.id || '', state: S.latest?.state || '' }, Date.now());
    S.dirty = true;
  }
  const c = $('clock').querySelector('span');
  c.textContent = hms(Date.now());
}, 1000);

/* ---------- header, progress, banner ---------- */
function renderHeader() {
  const conn = $('conn'); conn.replaceChildren();
  if (!S.everConnected) conn.append(el('span', { class: 'dot pulse' }), 'Connecting to ESP32…');
  else if (S.commsDown) conn.append(el('span', { class: 'dot critical pulse' }), 'No data');
  else conn.append(el('span', { class: 'dot good' }), S.demo ? 'Live · mock ESP32' : 'Live · ESP32');
  const src = S.latest?.source || '–';
  $('source').replaceChildren(el('span', { text: `Data: ${src}` }));
  $('source').title = src === 'SIMULATED' ? 'All values are simulated (no real hardware attached)' : 'Values measured by hardware';
}

function renderProcess() {
  const m = S.latest;
  const state = m?.state || 'IDLE';
  const faulted = state === 'FAULT_HOLD' || state === 'RESET';
  const curIdx = STEPS.indexOf(faulted ? S.lastProcState : state);
  const steps = $('steps'); steps.replaceChildren();
  STEPS.forEach((s, i) => {
    let cls = 'step';
    if (i === curIdx) cls += faulted ? ' stopped' : ' current';
    else if (i < curIdx) cls += ' done';
    if (i) steps.append(el('span', { class: 'step-arrow', 'aria-hidden': 'true', text: '›' }));
    steps.append(el('span', { class: cls, title: i === curIdx ? 'Current step' : '', text: STEP_LABEL[s] }));
  });
  if (faulted) {
    steps.append(el('span', { class: 'step-arrow', text: '›' }), el('span', { class: 'step stopped', text: STEP_LABEL[state] }));
  }
  const b = m?.batch;
  $('batchId').textContent = b ? `${b.id} · scenario “${m.scenario}”` : 'No batch yet';
  const fr = $('faultReason'); fr.replaceChildren();
  if (faulted && m.fault_reason) fr.append(chip('critical', '✕', `Stopped: ${m.fault_reason}`));
  else if (b?.final_result && state === 'COMPLETE') fr.append(chip(...RESULT_CHIP[b.final_result]));

  const bottles = $('bottles'); bottles.replaceChildren(el('span', { class: 'small muted', text: 'Bottles:' }));
  const fills = b?.fills || [];
  const target = m?.fill_target || 4;
  for (let i = 1; i <= target; i++) {
    const f = fills.find((x) => x.unit === i);
    let cls = 'bottle', label = `Bottle ${i}: not filled`;
    if (f) { cls += f.passed ? ' ok' : ' bad'; label = `Bottle ${i}: ${f.volume_ml.toFixed(1)} mL (${f.mass_g.toFixed(1)} g) ${f.passed ? 'accepted' : 'REJECTED'}`; }
    else if (m?.fill_unit === i && state === 'FILLING') { cls += ' now'; label = `Bottle ${i}: filling now`; }
    bottles.append(el('span', { class: cls, title: label, 'aria-label': label, text: f ? (f.passed ? '✓' : '✕') : i }));
  }
  const accepted = fills.filter((f) => f.passed).length;
  $('processNote').textContent = !m ? '' : b ? `${accepted} of ${target} accepted · process time ${Math.round(m.t_s)} s` : 'Waiting for a batch to be started';
}

function renderBanner() {
  const open = S.alarms.filter(needsAttention);
  const activeNow = open.filter((a) => !a.clearedAt);
  const n = open.length;
  const cnt = $('alarmCount'); cnt.textContent = n; cnt.classList.toggle('hidden', n === 0);
  const ban = $('banner');
  const pool = activeNow.length ? activeNow : open;
  const top = pool.slice().sort((a, b) => SEV[b.severity].rank - SEV[a.severity].rank || b.raisedAt - a.raisedAt)[0];
  const icon = ban.querySelector('.icon'), text = ban.querySelector('.text'), actions = ban.querySelector('.actions');
  actions.replaceChildren();
  if (!S.latest && !S.commsDown) { ban.className = 'banner ok'; icon.textContent = '…'; text.replaceChildren(el('b', { text: 'Waiting for data from the ESP32…' })); return; }
  if (!top) {
    ban.className = 'banner ok'; icon.textContent = '✓';
    text.replaceChildren(el('b', { text: 'All readings normal' }), el('span', { class: 'muted small', text: 'No active or unacknowledged alarms.' }));
    return;
  }
  ban.className = `banner ${top.severity}`;
  icon.textContent = SEV[top.severity].icon;
  const more = n > 1 ? ` · ${n} alarms need attention` : '';
  const when = top.clearedAt ? `Cleared at ${hms(top.clearedAt)}, not yet acknowledged` : `Since ${hms(top.raisedAt)}`;
  text.replaceChildren(el('b', { text: `${top.tag}: ${top.message}` }), el('span', { class: 'small', text: `${when}${more}` }));
  actions.append(
    el('button', { class: 'btn small', text: 'View alarms', onclick: () => showTab('alarms') }),
    el('button', { class: 'btn small', text: 'Acknowledge all', onclick: () => { S.alarms.forEach(ack); S.dirty = true; } }),
  );
}

/* ---------- overview ---------- */
const cards = {};
function buildOverview() {
  const root = $('tab-overview'); root.replaceChildren();
  const groups = [...new Set(S.meta.map((m) => m.group))];
  for (const g of groups) {
    root.append(el('div', { class: 'group-title', text: g }));
    const grid = el('div', { class: 'grid' });
    for (const m of S.meta.filter((x) => x.group === g)) {
      const c = {};
      c.chip = el('span');
      c.val = el('span', { text: '—' });
      c.root = el('div', { class: 'card', tabindex: '0', role: 'button', 'aria-label': `${m.name}, open trend`,
        onclick: () => { S.selTag = m.tag; showTab('trends'); },
        onkeydown: (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); S.selTag = m.tag; showTab('trends'); } } },
        el('div', { class: 'card-top' }, el('span', { class: 'tag', text: m.tag }), c.chip),
        el('div', { class: 'card-name', text: m.name }),
        el('div', { class: 'value' }, c.val, m.unit ? el('span', { class: 'unit', text: m.unit }) : null),
      );
      if (m.kind !== 'trip') {
        const lo = m.lo ?? m.scale_min, hi = m.hi ?? m.scale_max, span = m.scale_max - m.scale_min;
        const pct = (x) => `${Math.max(0, Math.min(100, (x - m.scale_min) / span * 100))}%`;
        const range = el('div', { class: 'range', title: `Normal range ${limitsText(m)}` });
        if (m.lo != null || m.hi != null) { const b = el('div', { class: 'band' }); b.style.left = pct(lo); b.style.width = `calc(${pct(hi)} - ${pct(lo)})`; range.append(b); }
        if (m.setpoint != null) { const s = el('div', { class: 'sp', title: `Setpoint ${m.setpoint} ${m.unit}` }); s.style.left = pct(m.setpoint); range.append(s); }
        c.marker = el('div', { class: 'marker' }); c.marker.style.left = '0%'; range.append(c.marker);
        c.pct = pct;
        c.root.append(range, el('div', { class: 'range-labels' }, el('span', { text: m.scale_min }), el('span', { text: limitsText(m) }), el('span', { text: m.scale_max })));
        c.spark = sv('svg', { class: 'spark', viewBox: '0 0 200 40', preserveAspectRatio: 'none', 'aria-hidden': 'true' });
        c.root.append(c.spark);
      }
      c.foot = el('div', { class: 'card-foot' });
      c.root.append(c.foot);
      cards[m.tag] = c;
      grid.append(c.root);
    }
    root.append(grid);
  }
}

function sparkPath(m, pts, w, h) {
  // Scale to the recent data plus the alarm limits, so small changes stay visible.
  let lo = Infinity, hi = -Infinity;
  for (const p of [...pts, m.lo, m.hi]) if (p != null) { lo = Math.min(lo, p); hi = Math.max(hi, p); }
  if (!isFinite(lo)) { lo = m.scale_min; hi = m.scale_max; }
  const padding = (hi - lo) * 0.12 || 1; lo -= padding; hi += padding;
  const y = (v) => h - 3 - (v - lo) / (hi - lo || 1) * (h - 6);
  const x = (i) => pts.length < 2 ? w : i / (pts.length - 1) * w;
  let d = '', pen = false;
  pts.forEach((p, i) => { if (p == null) { pen = false; return; } d += `${pen ? 'L' : 'M'}${x(i).toFixed(1)},${y(p).toFixed(1)}`; pen = true; });
  return { d, y };
}

function renderOverview() {
  const last = S.samples[S.samples.length - 1];
  const recent = S.samples.slice(-180);
  for (const m of S.meta) {
    const c = cards[m.tag]; if (!c) continue;
    const v = last ? last.v[m.tag] : null;
    const st = !last ? 'STALE' : (S.commsDown ? 'STALE' : last.st[m.tag]);
    const s = ST[st] || ST.STALE;
    const infoOnly = m.lo == null && m.hi == null && m.kind !== 'trip';
    c.root.className = `card ${BAD.has(st) ? s.cls : (st === 'OK' ? 'good' : '')}`;
    c.chip.replaceChildren(infoOnly && st === 'STANDBY' ? chip('neutral', 'i', 'Info only') : statusChip(st));
    c.val.textContent = fmt(m, v);
    if (c.marker) {
      c.marker.style.display = v == null ? 'none' : '';
      if (v != null) c.marker.style.left = c.pct(v);
      const pts = recent.map((r) => r.v[m.tag]);
      const { d, y } = sparkPath(m, pts, 200, 40);
      c.spark.replaceChildren();
      for (const lim of [m.lo, m.hi]) if (lim != null) {
        const yy = y(lim).toFixed(1);
        c.spark.append(sv('line', { x1: 0, x2: 200, y1: yy, y2: yy, stroke: 'var(--serious)', 'stroke-width': 1, 'stroke-dasharray': '3 3', 'vector-effect': 'non-scaling-stroke' }));
      }
      c.spark.append(sv('path', { d, fill: 'none', stroke: 'var(--series)', 'stroke-width': 2, 'stroke-linejoin': 'round', 'vector-effect': 'non-scaling-stroke' }));
    }
    let foot = '';
    if (infoOnly && st !== 'STALE' && !BAD.has(st)) foot = 'Information only · no alarm limit';
    else if (st === 'STANDBY') foot = `Not alarmed in this step · checked ${m.checked.charAt(0).toLowerCase() + m.checked.slice(1)}`;
    else if (st === 'STALE') foot = 'No recent data from the ESP32';
    else if (m.kind === 'trip') foot = 'Heater/chiller E-101 safety contact';
    else foot = `Normal ${limitsText(m)}${m.setpoint != null ? ` · setpoint ${m.setpoint}` : ''}`;
    c.foot.textContent = foot;
  }
}

/* ---------- trends ---------- */
function buildTrends() {
  const list = $('chanList'); list.replaceChildren();
  for (const m of S.meta) {
    const b = el('button', { class: 'chan-btn', 'aria-pressed': 'false', 'data-tag': m.tag, onclick: () => { S.selTag = m.tag; S.dirty = true; } },
      el('span', { class: 'dot' }), el('span', {}, el('span', { class: 'tag', text: m.tag }), el('br'), el('span', { text: m.name })),
      el('span', { class: 'num small', text: '—' }));
    list.append(b);
  }
  $('winSeg').addEventListener('click', (e) => { const w = e.target.dataset.win; if (w !== undefined) { S.win = +w; S.dirty = true; } });
  $('tableToggle').addEventListener('click', () => { S.showTable = !S.showTable; S.dirty = true; });
  const wrap = $('chartWrap');
  wrap.addEventListener('pointermove', (e) => drawCrosshair(e));
  wrap.addEventListener('pointerleave', () => { $('tooltip').classList.add('hidden'); const x = $('chart').querySelector('.xhair'); if (x) x.remove(); });
}

let chartGeom = null;
function niceTicks(lo, hi, n = 5) {
  const span = hi - lo || 1, step0 = span / n, mag = Math.pow(10, Math.floor(Math.log10(step0)));
  const step = [1, 2, 2.5, 5, 10].map((k) => k * mag).find((s) => span / s <= n) || mag * 10;
  const ticks = []; for (let v = Math.ceil(lo / step) * step; v <= hi + 1e-9; v += step) ticks.push(+v.toFixed(10));
  return ticks;
}

function renderTrends() {
  const m = S.byTag[S.selTag] || S.meta[0];
  const last = S.samples[S.samples.length - 1];
  for (const b of $('chanList').children) {
    const tag = b.dataset.tag, mm = S.byTag[tag];
    b.setAttribute('aria-pressed', String(tag === m.tag));
    const st = last ? last.st[tag] : 'STALE';
    b.querySelector('.dot').className = `dot ${BAD.has(st) ? ST[st].cls : (st === 'OK' ? 'good' : '')}`;
    b.lastElementChild.textContent = last ? `${fmt(mm, last.v[tag])} ${mm.unit}`.trim() : '—';
  }
  for (const b of $('winSeg').children) b.setAttribute('aria-pressed', String(+b.dataset.win === S.win));
  $('trendTitle').textContent = `${m.tag} · ${m.name}${m.unit ? ` (${m.unit})` : ''}`;
  $('tableToggle').textContent = S.showTable ? 'Hide data table' : 'Show data table';

  const data = S.win ? S.samples.slice(-S.win) : S.samples;
  const svg = $('chart'); svg.replaceChildren();
  const W = svg.clientWidth || 800, H = svg.clientHeight || 340;
  svg.setAttribute('viewBox', `0 0 ${W} ${H}`);
  svg.setAttribute('aria-label', `Trend of ${m.name}`);
  if (data.length < 2) { chartGeom = null; svg.append(Object.assign(sv('text', { x: W / 2, y: H / 2, 'text-anchor': 'middle', fill: 'var(--ink-2)' }), { textContent: 'Waiting for data…' })); $('trendNote').textContent = ''; renderTrendTable(m, data); return; }

  const L = 56, R = 18, T = 14, B = 30;
  let lo = Infinity, hi = -Infinity;
  for (const d of data) { const v = d.v[m.tag]; if (v != null) { lo = Math.min(lo, v); hi = Math.max(hi, v); } }
  for (const lim of [m.lo, m.hi]) if (lim != null) { lo = Math.min(lo, lim); hi = Math.max(hi, lim); }
  if (!isFinite(lo)) { lo = m.scale_min; hi = m.scale_max; }
  if (m.kind === 'trip') { lo = 0; hi = 1; }
  const padY = (hi - lo) * 0.08 || 1; lo -= padY; hi += padY;
  const t0 = data[0].ms, t1 = data[data.length - 1].ms;
  const x = (ms) => L + (ms - t0) / (t1 - t0 || 1) * (W - L - R);
  const y = (v) => T + (1 - (v - lo) / (hi - lo)) * (H - T - B);

  for (const tv of niceTicks(lo, hi)) {
    svg.append(sv('line', { x1: L, x2: W - R, y1: y(tv), y2: y(tv), stroke: 'var(--line)', 'stroke-width': 1 }));
    svg.append(Object.assign(sv('text', { x: L - 8, y: y(tv) + 4, 'text-anchor': 'end', 'font-size': 11, fill: 'var(--ink-2)', class: 'num' }), { textContent: +tv.toFixed(m.decimals + 1) }));
  }
  svg.append(sv('line', { x1: L, x2: W - R, y1: H - B, y2: H - B, stroke: 'var(--axis)', 'stroke-width': 1 }));
  const nx = Math.max(2, Math.floor((W - L - R) / 110));
  for (let i = 0; i <= nx; i++) {
    const ms = t0 + (t1 - t0) * i / nx;
    svg.append(Object.assign(sv('text', { x: x(ms), y: H - 10, 'text-anchor': i === 0 ? 'start' : i === nx ? 'end' : 'middle', 'font-size': 11, fill: 'var(--ink-2)' }), { textContent: hms(ms) }));
  }
  for (const [lim, name] of [[m.hi, 'High'], [m.lo, 'Low']]) if (lim != null) {
    svg.append(sv('line', { x1: L, x2: W - R, y1: y(lim), y2: y(lim), stroke: 'var(--serious)', 'stroke-width': 1.5, 'stroke-dasharray': '6 4' }));
    svg.append(Object.assign(sv('text', { x: W - R - 4, y: y(lim) - 5, 'text-anchor': 'end', 'font-size': 11, fill: 'var(--ink-2)' }), { textContent: `${name} limit ${lim} ${m.unit}` }));
  }
  if (m.setpoint != null) {
    svg.append(sv('line', { x1: L, x2: W - R, y1: y(m.setpoint), y2: y(m.setpoint), stroke: 'var(--axis)', 'stroke-width': 1, 'stroke-dasharray': '2 3' }));
    svg.append(Object.assign(sv('text', { x: L + 6, y: y(m.setpoint) - 5, 'font-size': 11, fill: 'var(--ink-2)' }), { textContent: `Setpoint ${m.setpoint}` }));
  }
  let d = '', pen = false, gaps = 0;
  for (const s of data) {
    const v = s.v[m.tag];
    if (v == null) { pen = false; gaps++; continue; }
    d += `${pen ? 'L' : 'M'}${x(s.ms).toFixed(1)},${y(v).toFixed(1)}`; pen = true;
  }
  svg.append(sv('path', { d, fill: 'none', stroke: 'var(--series)', 'stroke-width': 2, 'stroke-linejoin': 'round', 'stroke-linecap': 'round' }));
  const outs = data.filter((s) => BAD.has(s.st[m.tag]) && s.v[m.tag] != null);
  for (const s of outs.slice(-400)) svg.append(sv('circle', { cx: x(s.ms), cy: y(s.v[m.tag]), r: 4, fill: 'var(--critical)', stroke: 'var(--surface)', 'stroke-width': 2 }));
  chartGeom = { data, x, y, m, L, R, W, H, T, B };
  const outN = data.filter((s) => BAD.has(s.st[m.tag])).length;
  $('trendNote').textContent = `${data.length} samples shown (1 sample per process second). ${outN ? `${outN} out of range or missing (red dots / gaps).` : 'None out of range.'} Hover the chart for exact values.`;
  renderTrendTable(m, data);
}

function drawCrosshair(e) {
  const g = chartGeom; const tip = $('tooltip');
  if (!g) return;
  const svg = $('chart'), r = svg.getBoundingClientRect();
  const px = (e.clientX - r.left) * (g.W / r.width);
  if (px < g.L || px > g.W - g.R) { tip.classList.add('hidden'); return; }
  let lo = 0, hi = g.data.length - 1;
  while (hi - lo > 1) { const mid = (lo + hi) >> 1; if (g.x(g.data[mid].ms) < px) lo = mid; else hi = mid; }
  const s = Math.abs(g.x(g.data[lo].ms) - px) < Math.abs(g.x(g.data[hi].ms) - px) ? g.data[lo] : g.data[hi];
  let xh = svg.querySelector('.xhair'); if (xh) xh.remove();
  xh = sv('g', { class: 'xhair' });
  const cx = g.x(s.ms);
  xh.append(sv('line', { x1: cx, x2: cx, y1: g.T, y2: g.H - g.B, stroke: 'var(--ink-2)', 'stroke-width': 1 }));
  const v = s.v[g.m.tag];
  if (v != null) xh.append(sv('circle', { cx, cy: g.y(v), r: 5, fill: 'var(--series)', stroke: 'var(--surface)', 'stroke-width': 2 }));
  svg.append(xh);
  tip.replaceChildren(
    el('div', { class: 'tv' }, el('span', { class: 'key' }), `${fmt(g.m, v)} ${g.m.unit}`.trim()),
    el('div', {}, statusChip(s.st[g.m.tag])),
    el('div', { class: 'muted', text: `${hms(s.ms)} · process ${Math.round(s.t)} s` }),
    el('div', { class: 'muted', text: `${STEP_LABEL[s.state] || s.state}${s.batch ? ' · ' + s.batch : ''}` }),
  );
  tip.classList.remove('hidden');
  const wr = $('chartWrap').getBoundingClientRect();
  const left = e.clientX - wr.left + 14;
  tip.style.left = `${Math.min(left, wr.width - tip.offsetWidth - 4)}px`;
  tip.style.top = `${Math.max(0, e.clientY - wr.top - 20)}px`;
}

function renderTrendTable(m, data) {
  const box = $('trendTable');
  box.classList.toggle('hidden', !S.showTable);
  if (!S.showTable) return;
  const rows = data.slice(-200).reverse();
  box.replaceChildren(el('table', {},
    el('thead', {}, el('tr', {}, el('th', { text: 'Time' }), el('th', { class: 'num', text: 'Process (s)' }), el('th', { text: 'Step' }), el('th', { class: 'num', text: `Value${m.unit ? ` (${m.unit})` : ''}` }), el('th', { text: 'Status' }))),
    el('tbody', {}, rows.map((s) => el('tr', {},
      el('td', { class: 'num', text: hms(s.ms) }), el('td', { class: 'num', text: Math.round(s.t) }), el('td', { text: STEP_LABEL[s.state] || s.state }),
      el('td', { class: 'num', text: fmt(m, s.v[m.tag]) }), el('td', {}, statusChip(s.st[m.tag])))))));
}

/* ---------- alarms tab ---------- */
function renderAlarms() {
  for (const b of $('alarmSeg').children) b.setAttribute('aria-pressed', String(b.dataset.f === S.alarmFilter));
  const list = S.alarms.filter((a) => S.alarmFilter === 'all' ? true : S.alarmFilter === 'active' ? !a.clearedAt : needsAttention(a));
  const box = $('alarmTable');
  if (!list.length) {
    box.replaceChildren(el('div', { class: 'empty', text: S.alarmFilter === 'all' ? 'No alarms recorded yet.' : 'Nothing needs attention. 👍' }));
    return;
  }
  box.replaceChildren(el('table', {},
    el('thead', {}, el('tr', {}, ['Severity', 'Raised', 'Source', 'Message', 'Value', 'Step', 'Cleared', 'Acknowledged'].map((h) => el('th', { text: h })))),
    el('tbody', {}, list.slice(0, 500).map((a) => el('tr', { class: a.ackAt ? '' : 'unacked' },
      el('td', {}, chip(a.severity, SEV[a.severity].icon, SEV[a.severity].label)),
      el('td', { class: 'num', text: hms(a.raisedAt) }),
      el('td', { class: 'mono small', text: a.tag }),
      el('td', { text: a.message }),
      el('td', { class: 'num', text: a.value }),
      el('td', { text: STEP_LABEL[a.state] || a.state }),
      el('td', {}, a.clearedAt ? el('span', { class: 'num', text: hms(a.clearedAt) }) : chip('critical', '●', 'Active')),
      el('td', {}, a.ackAt ? el('span', { class: 'num muted', text: hms(a.ackAt) }) : el('button', { class: 'btn small', text: 'Acknowledge', onclick: () => { ack(a); S.dirty = true; } })),
    )))));
}

/* ---------- batch QC tab ---------- */
function renderBatch() {
  const sel = $('batchSel');
  if (sel.options.length !== S.batchOrder.length) {
    sel.replaceChildren(...S.batchOrder.slice().reverse().map((id) => el('option', { value: id, text: `${id} (${S.batches[id].scenario})` })));
  }
  if (S.selBatch) sel.value = S.selBatch;
  const b = S.batches[S.selBatch];
  const sum = $('batchSummary'), grid = $('batchGrid');
  if (!b) { sum.replaceChildren(el('div', { class: 'empty', text: 'No batch has started yet.' })); grid.replaceChildren(); return; }

  const res = b.final_result ? RESULT_CHIP[b.final_result] : ['info', '…', 'IN PROGRESS'];
  sum.replaceChildren(el('div', { class: 'result-big' },
    chip(...res),
    el('div', {},
      el('b', { text: b.final_result ? `Batch result: ${b.final_result.replace('_', ' ')}` : 'Batch still running — result is decided only after filling' }),
      el('div', { class: 'small muted', text: `Scenario “${b.scenario}” · current step: ${STEP_LABEL[b.state] || b.state}${b.fault ? ' · stopped because: ' + b.fault : ''}` }),
      el('div', { class: 'small muted', text: 'Rule: any FAIL → FAIL · otherwise any check not evaluated → NOT EVALUATED · otherwise PASS. Missing data never counts as a pass.' }),
    )));

  const checks = el('div', { class: 'checks' }, Object.entries(b.checks).map(([k, v]) => el('div', { class: 'check-row' }, el('span', { text: CHECK_LABEL[k] || k }), chip(...RESULT_CHIP[v]))));
  if (b.tracer_cv_percent != null) checks.append(el('div', { class: 'small muted', text: `Recorded tracer CV: ${b.tracer_cv_percent.toFixed(2)} %` }));

  const feeds = el('table', {},
    el('thead', {}, el('tr', {}, el('th', { text: 'Feed' }), el('th', { class: 'num', text: 'Target (g)' }), el('th', { class: 'num', text: 'Actual (g)' }), el('th', { class: 'num', text: 'Error' }), el('th', { text: 'Result' }))),
    el('tbody', {}, b.feeds.length ? b.feeds.map((f) => el('tr', {},
      el('td', { text: f.feed.replace('_', ' ') }), el('td', { class: 'num', text: f.target_mass_g.toFixed(2) }), el('td', { class: 'num', text: f.actual_mass_g.toFixed(2) }),
      el('td', { class: 'num', text: `${(f.error_fraction * 100).toFixed(2)} %` }), el('td', {}, f.passed ? chip('good', '✓', 'Within 5%') : chip('critical', '✕', 'Out of range')))) :
      el('tr', {}, el('td', { colspan: 5, class: 'muted', text: 'No feeds dosed yet.' }))));

  const fillRows = [];
  for (let i = 1; i <= 4; i++) {
    const f = b.fills.find((x) => x.unit === i);
    fillRows.push(el('tr', {}, el('td', { text: `Bottle ${i}` }),
      el('td', { class: 'num', text: f ? f.volume_ml.toFixed(1) : '—' }), el('td', { class: 'num', text: f ? f.mass_g.toFixed(1) : '—' }),
      el('td', {}, f ? (f.passed ? chip('good', '✓', 'Accepted') : chip('critical', '✕', 'Rejected')) : chip('neutral', '–', 'Not filled'))));
  }
  const fills = el('table', {},
    el('thead', {}, el('tr', {}, el('th', { text: 'Bottle' }), el('th', { class: 'num', text: 'Volume (mL)' }), el('th', { class: 'num', text: 'Mass on WI-105 (g)' }), el('th', { text: 'Result' }))),
    el('tbody', {}, fillRows));
  const fillNote = el('div', { class: 'small muted', style: 'margin-top:8px', text: b.total_accepted_guarded_ml != null ? `Total accepted after ±1 mL uncertainty safeguard: ${b.total_accepted_guarded_ml.toFixed(1)} mL (needs ≥ 400 mL)` : 'Total accepted output is checked after all 4 bottles.' });

  const tl = el('div', { class: 'timeline' }, S.events.filter((e) => e.batch === S.selBatch).slice().reverse().map((e) =>
    el('div', { class: 'tl-row' }, el('span', { class: 'num muted', text: hms(e.ms) }),
      el('span', {}, el('b', { text: `${STEP_LABEL[e.from] || e.from} → ${STEP_LABEL[e.to] || e.to}` }), e.reason ? el('span', { class: 'muted', text: ` · ${e.reason}` }) : null))));

  grid.replaceChildren(
    el('div', { class: 'panel' }, el('div', { class: 'panel-head' }, el('h3', { text: 'Six mandatory checks' })), el('div', { class: 'panel-body' }, checks)),
    el('div', { class: 'panel' }, el('div', { class: 'panel-head' }, el('h3', { text: 'Bottles (individual fills)' })), el('div', { class: 'panel-body' }, fills, fillNote)),
    el('div', { class: 'panel' }, el('div', { class: 'panel-head' }, el('h3', { text: 'Feed doses' })), el('div', { class: 'panel-body' }, feeds)),
    el('div', { class: 'panel' }, el('div', { class: 'panel-head' }, el('h3', { text: 'Step timeline' })), el('div', { class: 'panel-body' }, tl)),
  );
}

/* ---------- sensors tab (static) ---------- */
function buildSensors() {
  $('sensorTable').replaceChildren(el('table', {},
    el('thead', {}, el('tr', {}, ['Tag', 'Name', 'Group', 'Unit', 'Alarm limits', 'Setpoint', 'Checked when', 'Where the numbers come from'].map((h) => el('th', { text: h })))),
    el('tbody', {}, S.meta.map((m) => el('tr', {},
      el('td', { class: 'mono', text: m.tag }), el('td', { text: m.name }), el('td', { text: m.group }), el('td', { text: m.unit || '—' }),
      el('td', { class: 'num', text: limitsText(m) }), el('td', { class: 'num', text: m.setpoint ?? '—' }), el('td', { text: m.checked }),
      el('td', {}, m.source, m.assumption ? el('span', {}, ' ', el('span', { class: 'badge-assume', text: 'includes assumption' })) : null))))));
}

/* ---------- Excel export ---------- */
function exportExcel() {
  const meta = S.meta;
  const readings = {
    name: 'Readings',
    cols: [{ h: 'Timestamp', w: 20, type: 'd' }, { h: 'Process time (s)', w: 15, type: 'n' }, { h: 'Batch', w: 12 }, { h: 'Step', w: 15 }, { h: 'Scenario', w: 15 }, { h: 'Data source', w: 12 },
      ...meta.flatMap((m) => [{ h: `${m.tag} ${m.name}${m.unit ? ` (${m.unit})` : ''}`, w: Math.max(16, m.name.length + 10), type: 'n' }, { h: `${m.tag} status`, w: 14 }])],
    rows: S.samples.map((s) => [s.ms, s.t, s.batch, s.state, s.scenario, s.source, ...meta.flatMap((m) => [s.v[m.tag], s.st[m.tag]])]),
  };
  const alarms = {
    name: 'Alarms',
    cols: [{ h: 'Raised', w: 20, type: 'd' }, { h: 'Cleared', w: 20, type: 'd' }, { h: 'Acknowledged', w: 20, type: 'd' }, { h: 'Severity', w: 10 }, { h: 'Source', w: 12 }, { h: 'Message', w: 60 }, { h: 'Value', w: 14 }, { h: 'Batch', w: 12 }, { h: 'Step', w: 15 }],
    rows: S.alarms.slice().reverse().map((a) => [a.raisedAt, a.clearedAt, a.ackAt, SEV[a.severity].label, a.tag, a.message, a.value, a.batch, a.state]),
  };
  const checkKeys = Object.keys(CHECK_LABEL);
  const batches = {
    name: 'Batch QC',
    cols: [{ h: 'Batch', w: 12 }, { h: 'Scenario', w: 15 }, { h: 'Final result', w: 15 }, { h: 'Last step', w: 14 }, { h: 'Fault reason', w: 34 },
      ...checkKeys.map((k) => ({ h: CHECK_LABEL[k], w: 22 })), { h: 'Tracer CV (%)', w: 12, type: 'n' }, { h: 'Total accepted, guarded (mL)', w: 16, type: 'n' },
      ...[1, 2, 3, 4].flatMap((i) => [{ h: `Bottle ${i} (mL)`, w: 12, type: 'n' }, { h: `Bottle ${i} (g)`, w: 12, type: 'n' }, { h: `Bottle ${i} result`, w: 13 }]),
      ...['water', 'glycerol', 'xanthan_slurry', 'dye'].map((f) => ({ h: `${f} actual (g)`, w: 14, type: 'n' }))],
    rows: S.batchOrder.map((id) => {
      const b = S.batches[id];
      return [id, b.scenario, b.final_result || 'IN PROGRESS', b.state, b.fault || '', ...checkKeys.map((k) => b.checks[k]), b.tracer_cv_percent, b.total_accepted_guarded_ml,
        ...[1, 2, 3, 4].flatMap((i) => { const f = b.fills.find((x) => x.unit === i); return f ? [f.volume_ml, f.mass_g, f.passed ? 'Accepted' : 'Rejected'] : [null, null, 'Not filled']; }),
        ...['water', 'glycerol', 'xanthan_slurry', 'dye'].map((n) => { const f = b.feeds.find((x) => x.feed === n); return f ? f.actual_mass_g : null; })];
    }),
  };
  const events = {
    name: 'Step log',
    cols: [{ h: 'Time', w: 20, type: 'd' }, { h: 'Batch', w: 12 }, { h: 'From', w: 15 }, { h: 'To', w: 15 }, { h: 'Reason', w: 50 }],
    rows: S.events.map((e) => [e.ms, e.batch, e.from, e.to, e.reason]),
  };
  const sensors = {
    name: 'Sensors',
    cols: [{ h: 'Tag', w: 11 }, { h: 'Name', w: 30 }, { h: 'Group', w: 16 }, { h: 'Unit', w: 7 }, { h: 'Low limit', w: 10, type: 'n' }, { h: 'High limit', w: 10, type: 'n' }, { h: 'Setpoint', w: 10, type: 'n' }, { h: 'Checked when', w: 45 }, { h: 'Source', w: 80 }, { h: 'Includes assumption', w: 10 }],
    rows: meta.map((m) => [m.tag, m.name, m.group, m.unit, m.lo, m.hi, m.setpoint, m.checked, m.source, m.assumption ? 'Yes' : 'No']),
  };
  const bytes = XLSX_MINI.build([readings, alarms, batches, events, sensors]);
  const blob = new Blob([bytes], { type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' });
  const d = new Date();
  const a = el('a', { href: URL.createObjectURL(blob), download: `pharmapod_data_${d.getFullYear()}${pad(d.getMonth() + 1)}${pad(d.getDate())}_${pad(d.getHours())}${pad(d.getMinutes())}${pad(d.getSeconds())}.xlsx` });
  document.body.append(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 5000);
}

/* ---------- demo controls (only when served by mock_esp32.py) ---------- */
const SCEN_LABEL = { normal: 'Normal batch', dose_error: 'Dose error', temp_excursion: 'Temperature excursion', sensor_failure: 'Sensor failure', missing_qc: 'Missing QC result', bad_fill: 'Bad fill' };
const INJ_LABEL = { tshh_trip: 'Heater/chiller trip', rail_overshoot: '5 V overshoot', supply_sag: '24 V supply sag', comms_loss: 'Lose connection 8 s' };
// Steps where a batch is running: Start is off, Stop is on (same rule as the mock).
const BUSY = new Set(['PRECHECK', 'DOSING', 'MIXING', 'CONDITIONING', 'IN_PROCESS_QC', 'FILLING', 'FINAL_QC']);
async function post(path, body) {
  const r = await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  const res = await r.json().catch(() => null);
  if (r.ok && res) S.demo = res;
  else S.runError = res?.error || `Request failed (${r.status})`;
  renderDemo();
}
function buildDemo() {
  if (!S.demo) return;
  $('demo').classList.remove('hidden');
  const inj = $('demoInject'), sp = $('demoSpeed');
  $('scenSel').replaceChildren(...S.demo.scenarios.map((s) => el('option', { value: s, text: SCEN_LABEL[s] || s })));
  $('scenSel').value = S.demo.scenario;
  $('startBtn').addEventListener('click', () => { S.runError = ''; post('api/start', { name: $('scenSel').value }); });
  $('stopBtn').addEventListener('click', () => { S.runError = ''; post('api/stop', {}); });
  for (const f of S.demo.injections) inj.append(el('button', { class: 'btn small', text: INJ_LABEL[f] || f, onclick: () => post('api/inject', { fault: f }) }));
  for (const x of [1, 10, 50]) sp.append(el('button', { class: 'btn small', 'data-x': x, text: `${x}×`, onclick: () => post('api/speed', { speed: x }) }));
  renderDemo();
}
function renderDemo() {
  if (!S.demo) return;
  const state = S.latest?.state || S.demo.state || 'IDLE';
  const busy = BUSY.has(state);
  $('startBtn').disabled = busy;
  $('stopBtn').disabled = state === 'IDLE' || state === 'COMPLETE';
  const b = S.latest?.batch, last = S.batches[S.batchOrder[S.batchOrder.length - 1]];
  let note;
  if (S.runError) note = S.runError;
  else if (busy) note = `Running ${b ? b.id : 'batch'} · ${SCEN_LABEL[S.latest.scenario] || S.latest.scenario} · ${STEP_LABEL[state]}`;
  else if (state === 'FAULT_HOLD' || state === 'RESET') note = 'Batch stopped by a fault · press Start for a new batch';
  else if (state === 'COMPLETE' || last) note = `Ready · last batch ${last ? last.id + ': ' + (RESULT_CHIP[last.final_result]?.[2] || last.state) : 'finished'} · press Start for a new batch`;
  else note = 'Ready · choose a scenario and press Start batch';
  $('runNote').textContent = note;
  $('runNote').className = 'small ' + (S.runError ? 'critical-text' : 'muted');
  for (const b of $('demoSpeed').querySelectorAll('button')) b.classList.toggle('active', +b.dataset.x === S.demo.speed);
}

/* ---------- tabs, theme, render loop ---------- */
function showTab(name) {
  S.tab = name;
  for (const t of document.querySelectorAll('.tab')) t.setAttribute('aria-selected', String(t.dataset.tab === name));
  for (const id of ['overview', 'trends', 'alarms', 'batch', 'sensors']) $('tab-' + id).classList.toggle('hidden', id !== name);
  S.dirty = true;
  window.scrollTo({ top: 0 });
}
function initTheme() {
  const order = ['auto', 'light', 'dark'];
  let mode = localStorage.getItem('pp-theme') || 'auto';
  const apply = () => {
    if (mode === 'auto') document.documentElement.removeAttribute('data-theme');
    else document.documentElement.setAttribute('data-theme', mode);
    $('themeBtn').querySelector('span').textContent = mode[0].toUpperCase() + mode.slice(1);
  };
  $('themeBtn').addEventListener('click', () => { mode = order[(order.indexOf(mode) + 1) % 3]; localStorage.setItem('pp-theme', mode); apply(); S.dirty = true; });
  apply();
}

function render() {
  renderHeader(); renderProcess(); renderBanner(); renderDemo();
  if (S.tab === 'overview') renderOverview();
  else if (S.tab === 'trends') renderTrends();
  else if (S.tab === 'alarms') renderAlarms();
  else if (S.tab === 'batch') renderBatch();
}
setInterval(() => { if (S.dirty) { S.dirty = false; render(); } }, 250);
window.addEventListener('resize', () => { S.dirty = true; });

async function init() {
  initTheme();
  for (const t of document.querySelectorAll('.tab')) t.addEventListener('click', () => showTab(t.dataset.tab));
  $('alarmSeg').addEventListener('click', (e) => { if (e.target.dataset.f) { S.alarmFilter = e.target.dataset.f; S.dirty = true; } });
  $('ackAll').addEventListener('click', () => { S.alarms.forEach(ack); S.dirty = true; });
  $('batchSel').addEventListener('change', (e) => { S.selBatch = e.target.value; S.dirty = true; });
  $('exportBtn').addEventListener('click', exportExcel);

  const cfg = await (await fetch('channels.json')).json();
  S.meta = cfg.channels;
  for (const m of S.meta) S.byTag[m.tag] = m;
  buildOverview(); buildTrends(); buildSensors();
  try { const r = await fetch('api/info'); if (r.ok) S.demo = await r.json(); } catch (_) { /* real ESP32: no demo API */ }
  buildDemo();
  connect();
  render();
}
init();
