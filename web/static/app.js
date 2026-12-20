/* KD240 TSN Sync: ovladanie pohonu a osciloskop (bez externych kniznic).
   Data: Server-Sent Events /api/stream (500 Hz ziva vzorka, 20 sprav/s), zachytenie /api/capture (2 kHz).
   Vsetok text z dat a zo servera ide do DOM cez textContent. */
"use strict";

(() => {
  const $ = (id) => document.getElementById(id);
  const COLS = ["wref", "w1", "w2", "e", "u1", "u2", "skew", "lat", "st2"];
  const LIVE_SECONDS = 24;
  const LIVE_HZ = 500;
  const CAPTURE_MARGIN_S = 0.6;

  // ---------- formatovanie ----------
  const nfCache = new Map();
  function nf(d) {
    let f = nfCache.get(d);
    if (!f) {
      f = new Intl.NumberFormat("sk-SK", { minimumFractionDigits: d, maximumFractionDigits: d });
      nfCache.set(d, f);
    }
    return f;
  }
  function fmt(v, d = 0) {
    if (v == null || !Number.isFinite(v)) return "–";
    const s = nf(d).format(Math.abs(v) < 0.5 * 10 ** -d ? 0 : v);
    return s.replace("-", "−");
  }
  // v tabulke: velke cisla bez zbytocnych desatinnych miest, aby sa stlpce zmestili
  function fmtc(v, d) {
    if (!Number.isFinite(v)) return "–";
    const a = Math.abs(v);
    return fmt(v, a >= 1000 ? 0 : a >= 100 ? Math.min(d, 1) : d);
  }
  function decimalsOf(step) {
    const s = String(+step.toFixed(6));
    const i = s.indexOf(".");
    return i < 0 ? 0 : s.length - i - 1;
  }

  // ---------- kanaly a panely ----------
  const CH = {
    wref: { name: "Žiadaná", short: "Žiadaná", unit: "ot/min", d: 0, dt: 0, key: "ref", color: "--s-ref", width: 1.5 },
    w1: { name: "Motor 1", short: "Motor 1", unit: "ot/min", d: 1, dt: 1, key: "m1", color: "--s-m1", width: 2 },
    w2: { name: "Motor 2", short: "Motor 2", unit: "ot/min", d: 1, dt: 1, key: "m2", color: "--s-m2", width: 2 },
    e: { name: "Chyba θ₂ − θ₁", short: "Chyba", unit: "°", d: 2, dt: 2, key: "err", color: "--s-err", width: 2 },
    u1: { name: "Napätie motor 1", short: "Vq 1", unit: "V", d: 3, dt: 2, key: "m1", color: "--s-m1", width: 2 },
    u2: { name: "Napätie motor 2", short: "Vq 2", unit: "V", d: 3, dt: 2, key: "m2", color: "--s-m2", width: 2 },
    skew: { name: "Posun vzoriek", short: "Posun", unit: "µs", d: 1, dt: 1, key: "skew", color: "--s-skew", width: 2 },
    lat: { name: "Latencia siete", short: "Latencia", unit: "ms", d: 3, dt: 3, key: null },
  };
  const PANES = [
    { id: "speed", series: ["wref", "w1", "w2"], minSpan: 20, zero: false, symmetric: false },
    { id: "err", series: ["e"], minSpan: 1, zero: true, symmetric: true },
    { id: "volt", series: ["u1", "u2"], minSpan: 0.2, zero: true, symmetric: false },
    { id: "skew", series: ["skew"], minSpan: 20, zero: true, symmetric: true },
  ];
  const TABLE_ROWS = ["wref", "w1", "w2", "e", "u1", "u2", "skew", "lat"];

  const TX_STATES = {
    OFF: ["neutral", "Vypnutý"], STARTING: ["warning", "Štartuje"], RUN: ["good", "Beží"],
    STOPPING: ["neutral", "Vypína sa"], FAULT: ["critical", "Porucha"],
  };
  const RX_STATES = {
    OFFLINE: ["serious", "Bez spojenia"], WAIT: ["neutral", "Čaká na pakety"], RUN: ["good", "Sleduje"],
    OFF: ["neutral", "Uvoľnený"], FAULT: ["critical", "Porucha"],
  };
  const EVENT_SEV = { info: "info", good: "good", warn: "warning", critical: "critical" };

  // ikony: konstantne SVG, farba cez triedu (currentColor)
  const ICONS = {
    good: '<svg class="sev-good" width="14" height="14" viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="7" fill="currentColor"/><path d="M4.6 8.3l2.1 2.1 4.7-4.8" fill="none" stroke="#fff" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    warning: '<svg class="sev-warning" width="14" height="14" viewBox="0 0 16 16" aria-hidden="true"><path d="M8 1.2l7 13H1z" fill="currentColor" stroke="currentColor" stroke-linejoin="round"/><path d="M8 6v3.6" stroke="#0b0b0b" stroke-width="1.7" stroke-linecap="round"/><circle cx="8" cy="11.9" r="1" fill="#0b0b0b"/></svg>',
    serious: '<svg class="sev-serious" width="14" height="14" viewBox="0 0 16 16" aria-hidden="true"><path d="M8 .8L15.2 8 8 15.2.8 8z" fill="currentColor"/><path d="M8 4.6v4" stroke="#fff" stroke-width="1.7" stroke-linecap="round"/><circle cx="8" cy="11.2" r="1" fill="#fff"/></svg>',
    critical: '<svg class="sev-critical" width="14" height="14" viewBox="0 0 16 16" aria-hidden="true"><path d="M5.1 1h5.8L15 5.1v5.8L10.9 15H5.1L1 10.9V5.1z" fill="currentColor"/><path d="M5.6 5.6l4.8 4.8M10.4 5.6l-4.8 4.8" stroke="#fff" stroke-width="1.7" stroke-linecap="round"/></svg>',
    neutral: '<svg class="sev-neutral" width="14" height="14" viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="5.8" fill="none" stroke="currentColor" stroke-width="2"/></svg>',
    info: '<svg class="sev-neutral" width="14" height="14" viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="7" fill="currentColor" fill-opacity=".28"/><path d="M8 7.2v4" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/><circle cx="8" cy="4.9" r="1" fill="currentColor"/></svg>',
  };
  function icon(sev) {
    const t = document.createElement("template");
    t.innerHTML = ICONS[sev] || ICONS.neutral;
    return t.content.firstChild;
  }
  function span(cls, text) {
    const s = document.createElement("span");
    s.className = cls;
    s.textContent = text;
    return s;
  }

  // ---------- zdroje dat ----------
  class Ring {
    constructor(seconds, hz) {
      this.n = Math.ceil(seconds * hz);
      this.dt = 1 / hz;
      this.T = new Float64Array(this.n);
      this.C = {};
      for (const c of COLS) this.C[c] = new Float32Array(this.n);
      this.clear();
    }
    clear() { this.start = 0; this.count = 0; }
    t(i) { return this.T[(this.start + i) % this.n]; }
    v(c, i) { return this.C[c][(this.start + i) % this.n]; }
    get lastT() { return this.count ? this.t(this.count - 1) : NaN; }
    push(chunk) {
      const m = chunk.t.length;
      for (let j = 0; j < m; j++) {
        const t = chunk.t[j];
        if (this.count && t < this.lastT - 0.5) this.clear();     // server zacal novy cas
        let pos;
        if (this.count < this.n) { pos = (this.start + this.count) % this.n; this.count++; }
        else { pos = this.start; this.start = (this.start + 1) % this.n; }
        this.T[pos] = t;
        for (const c of COLS) {
          const v = chunk[c][j];
          this.C[c][pos] = v == null ? NaN : v;
        }
      }
    }
    snapshot() {
      const T = new Float64Array(this.count);
      const C = {};
      for (const c of COLS) C[c] = new Float32Array(this.count);
      for (let i = 0; i < this.count; i++) {
        T[i] = this.t(i);
        for (const c of COLS) C[c][i] = this.v(c, i);
      }
      return new ArraySrc(T, C, this.dt);
    }
  }
  class ArraySrc {
    constructor(T, C, dt) { this.T = T; this.C = C; this.dt = dt; this.count = T.length; }
    t(i) { return this.T[i]; }
    v(c, i) { return this.C[c][i]; }
    get lastT() { return this.count ? this.T[this.count - 1] : NaN; }
    static fromCapture(cap) {
      const n = cap.t.length;
      const T = Float64Array.from(cap.t);
      const C = {};
      for (const c of COLS) {
        const a = new Float32Array(n);
        const src = cap[c];
        for (let i = 0; i < n; i++) a[i] = src[i] == null ? NaN : src[i];
        C[c] = a;
      }
      return new ArraySrc(T, C, 1 / (cap.sample_hz || 2000));
    }
  }
  function lowerBound(src, t) {
    let lo = 0, hi = src.count;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (src.t(mid) < t) lo = mid + 1; else hi = mid;
    }
    return lo;
  }

  // ---------- stav ----------
  const live = new Ring(LIVE_SECONDS, LIVE_HZ);
  const S = {
    mode: "live",            // live | hold | capture
    span: 10,
    view: null,              // {t0, t1} pre hold/capture
    full: null,              // povodne okno pre dvojklik
    src: live,
    enabled: Object.fromEntries(COLS.map((c) => [c, true])),
    status: null,
    connected: false,
    lastArrival: 0,
    armed: false,
    lastWref: NaN,
    pendingTrig: null,
    trig: null,
    trigText: "",
    hoverX: null,
    drag: null,
    dirty: true,
    stats: null,
  };
  let colors = {};
  function readColors() {
    const cs = getComputedStyle(document.documentElement);
    const g = (n) => cs.getPropertyValue(n).trim();
    colors = {
      surface: g("--surface"), grid: g("--grid"), axis: g("--axis"), text: g("--text"),
      text2: g("--text-2"), text3: g("--text-3"), warning: g("--warning"),
    };
    for (const c of Object.values(CH)) if (c.color) c.stroke = g(c.color);
    S.dirty = true;
  }

  // ---------- panely (canvas) ----------
  const dpr = () => window.devicePixelRatio || 1;
  const panes = PANES.map((p) => {
    const el = document.querySelector(`.pane[data-pane="${p.id}"]`);
    const canvas = el.querySelector("canvas");
    return { ...p, el, canvas, ctx: canvas.getContext("2d"), w: 0, h: 0, disp: null };
  });
  const M = { L: 58, R: 12, T: 6, B: 6, BX: 24 };
  function resize() {
    for (const p of panes) {
      const r = p.canvas.getBoundingClientRect();
      p.w = Math.max(10, r.width);
      p.h = Math.max(10, r.height);
      p.canvas.width = Math.round(p.w * dpr());
      p.canvas.height = Math.round(p.h * dpr());
    }
    S.dirty = true;
  }
  new ResizeObserver(resize).observe($("panes"));

  function niceStep(raw) {
    if (!(raw > 0)) return 1;
    const p = 10 ** Math.floor(Math.log10(raw));
    const n = raw / p;
    return (n <= 1 ? 1 : n <= 2 ? 2 : n <= 2.5 ? 2.5 : n <= 5 ? 5 : 10) * p;
  }

  function currentWindow(now) {
    if (S.mode === "live") {
      const last = live.lastT;
      if (!Number.isFinite(last)) return null;
      const lead = Math.min((now - S.lastArrival) / 1000, 0.1);
      const t1 = last + Math.max(0, lead);
      return { t0: t1 - S.span, t1, ref: t1 };
    }
    if (!S.view) return null;
    const ref = S.trig != null ? S.trig : S.full ? S.full.t1 : S.view.t1;
    return { t0: S.view.t0, t1: S.view.t1, ref };
  }

  function targetRange(p, src, i0, i1) {
    let lo = Infinity, hi = -Infinity;
    for (const c of p.series) {
      if (!S.enabled[c]) continue;
      for (let i = i0; i < i1; i++) {
        const v = src.v(c, i);
        if (v < lo) lo = v;
        if (v > hi) hi = v;
      }
    }
    if (!Number.isFinite(lo)) return null;
    if (p.zero) { lo = Math.min(lo, 0); hi = Math.max(hi, 0); }
    if (p.symmetric) { const a = Math.max(Math.abs(lo), Math.abs(hi)); lo = -a; hi = a; }
    if (hi - lo < p.minSpan) {
      const c = p.symmetric ? 0 : (hi + lo) / 2;
      lo = c - p.minSpan / 2; hi = c + p.minSpan / 2;
      if (p.zero && !p.symmetric && lo < 0 && (hi + lo) / 2 >= 0) { hi -= lo; lo = 0; }
    }
    const pad = (hi - lo) * 0.08;
    return { lo: lo - pad, hi: hi + pad };
  }

  function updateDisp(p, tr, dt) {
    if (!tr) { if (!p.disp) p.disp = { lo: -1, hi: 1 }; return; }
    if (!p.disp || S.mode !== "live") { p.disp = { ...tr }; return; }
    const k = 1 - Math.exp(-dt / 1.2);       // rozsah sa rozsiri hned, zuzi plynulo
    p.disp.lo = tr.lo < p.disp.lo ? tr.lo : p.disp.lo + (tr.lo - p.disp.lo) * k;
    p.disp.hi = tr.hi > p.disp.hi ? tr.hi : p.disp.hi + (tr.hi - p.disp.hi) * k;
  }

  function drawSeries(ctx, src, c, i0, i1, xOf, yOf, pw) {
    const ch = CH[c];
    ctx.strokeStyle = ch.stroke;
    ctx.lineWidth = ch.width;
    ctx.lineJoin = "round";
    ctx.lineCap = "round";
    ctx.beginPath();
    const gap = src.dt * 4.5;
    let pen = false;
    let prevT = -Infinity;
    if (i1 - i0 <= pw * 2) {
      for (let i = i0; i < i1; i++) {
        const t = src.t(i), v = src.v(c, i);
        if (!Number.isFinite(v)) { pen = false; prevT = t; continue; }
        if (t - prevT > gap) pen = false;
        const x = xOf(t), y = yOf(v);
        if (pen) ctx.lineTo(x, y); else ctx.moveTo(x, y);
        pen = true;
        prevT = t;
      }
    } else {
      // vela bodov na pixel: min/max kazdeho stlpca pixelov (zachova spicky ako osciloskop)
      let col = null, mn = 0, mx = 0, first = 0, last = 0;
      const flush = () => {
        if (col === null) return;
        const x = col + 0.5;
        if (pen) ctx.lineTo(x, yOf(first)); else ctx.moveTo(x, yOf(first));
        ctx.lineTo(x, yOf(mn));
        ctx.lineTo(x, yOf(mx));
        ctx.lineTo(x, yOf(last));
        pen = true;
        col = null;
      };
      for (let i = i0; i < i1; i++) {
        const t = src.t(i), v = src.v(c, i);
        if (!Number.isFinite(v) || t - prevT > gap) { flush(); pen = false; }
        prevT = t;
        if (!Number.isFinite(v)) continue;
        const x = Math.floor(xOf(t));
        if (x !== col) { flush(); col = x; mn = mx = first = last = v; }
        else { if (v < mn) mn = v; if (v > mx) mx = v; last = v; }
      }
      flush();
    }
    ctx.stroke();
  }

  function nearestIndex(src, t) {
    if (!src.count) return -1;
    let i = lowerBound(src, t);
    if (i >= src.count) i = src.count - 1;
    if (i > 0 && Math.abs(src.t(i - 1) - t) < Math.abs(src.t(i) - t)) i--;
    return Math.abs(src.t(i) - t) <= src.dt * 3 ? i : -1;
  }

  function drawPane(p, win, isLast, dt) {
    const ctx = p.ctx;
    const r = dpr();
    ctx.setTransform(r, 0, 0, r, 0, 0);
    ctx.clearRect(0, 0, p.w, p.h);
    const B = isLast ? M.BX : M.B;
    const pw = p.w - M.L - M.R, ph = p.h - M.T - B;
    if (pw < 20 || ph < 12) return;
    ctx.fillStyle = colors.surface;
    ctx.fillRect(M.L, M.T, pw, ph);
    if (!win) return;
    const src = S.src;
    const { t0, t1 } = win;
    const xOf = (t) => M.L + ((t - t0) / (t1 - t0)) * pw;
    const i0 = Math.max(0, lowerBound(src, t0) - 1);
    const i1 = Math.min(src.count, lowerBound(src, t1) + 1);
    updateDisp(p, targetRange(p, src, i0, i1), dt);
    const { lo, hi } = p.disp;
    const yOf = (v) => M.T + ((hi - v) / (hi - lo)) * ph;

    ctx.font = "11px system-ui, 'Segoe UI', sans-serif";
    ctx.lineWidth = 1;
    // mriezka Y
    const ystep = niceStep((hi - lo) / Math.max(3, Math.floor(ph / 30)));
    const yd = decimalsOf(ystep);
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    for (let v = Math.ceil(lo / ystep) * ystep; v <= hi + 1e-9; v += ystep) {
      const y = Math.round(yOf(v)) + 0.5;
      ctx.strokeStyle = Math.abs(v) < ystep * 1e-6 && p.zero ? colors.axis : colors.grid;
      ctx.beginPath(); ctx.moveTo(M.L, y); ctx.lineTo(M.L + pw, y); ctx.stroke();
      ctx.fillStyle = colors.text2;
      ctx.fillText(fmt(v, yd), M.L - 8, y);
    }
    // mriezka X (casove znacky relativne k ref: v zivom obraze k "teraz")
    const xstep = niceStep((t1 - t0) / Math.max(2, pw / 110));
    const xd = decimalsOf(xstep);
    ctx.textAlign = "center";
    ctx.textBaseline = "top";
    const k0 = Math.ceil((t0 - win.ref) / xstep - 1e-9), k1 = Math.floor((t1 - win.ref) / xstep + 1e-9);
    for (let k = k0; k <= k1; k++) {
      const t = win.ref + k * xstep;
      const x = Math.round(xOf(t)) + 0.5;
      ctx.strokeStyle = colors.grid;
      ctx.beginPath(); ctx.moveTo(x, M.T); ctx.lineTo(x, M.T + ph); ctx.stroke();
      if (isLast) {
        ctx.fillStyle = colors.text2;
        const lbl = k === 0 ? (S.mode === "live" ? "teraz" : S.trig != null ? "zmena" : "0 s") : fmt(k * xstep, xd) + " s";
        ctx.fillText(lbl, Math.min(Math.max(x, M.L + 16), M.L + pw - 16), M.T + ph + 6);
      }
    }

    ctx.save();
    ctx.beginPath();
    ctx.rect(M.L, M.T, pw, ph);
    ctx.clip();
    if (S.trig != null && S.mode !== "live") {
      const x = Math.round(xOf(S.trig)) + 0.5;
      ctx.strokeStyle = colors.text2;
      ctx.lineWidth = 1.5;
      ctx.setLineDash([6, 4]);
      ctx.beginPath(); ctx.moveTo(x, M.T); ctx.lineTo(x, M.T + ph); ctx.stroke();
      ctx.setLineDash([]);
    }
    for (const c of p.series) if (S.enabled[c]) drawSeries(ctx, src, c, i0, i1, xOf, yOf, pw);
    ctx.restore();

    // kurzor
    if (S.hoverX != null && S.hoverX >= M.L && S.hoverX <= M.L + pw) {
      const x = Math.round(S.hoverX) + 0.5;
      ctx.strokeStyle = colors.text3;
      ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(x, M.T); ctx.lineTo(x, M.T + ph); ctx.stroke();
      const t = t0 + ((S.hoverX - M.L) / pw) * (t1 - t0);
      const i = nearestIndex(src, t);
      if (i >= 0) {
        for (const c of p.series) {
          if (!S.enabled[c]) continue;
          const v = src.v(c, i);
          if (!Number.isFinite(v) || v < lo || v > hi) continue;
          ctx.beginPath();
          ctx.arc(xOf(src.t(i)), yOf(v), 4, 0, Math.PI * 2);
          ctx.fillStyle = CH[c].stroke;
          ctx.strokeStyle = colors.surface;
          ctx.lineWidth = 2;
          ctx.fill(); ctx.stroke();
        }
      }
    }
    if (isLast) p.plot = { pw, xOf };
  }

  // ---------- tooltip ----------
  const tooltip = $("tooltip");
  function updateTooltip(win) {
    const last = panes[panes.length - 1];
    if (S.hoverX == null || !win || !last.plot) { tooltip.hidden = true; return; }
    const pw = last.plot.pw;
    if (S.hoverX < M.L || S.hoverX > M.L + pw) { tooltip.hidden = true; return; }
    const t = win.t0 + ((S.hoverX - M.L) / pw) * (win.t1 - win.t0);
    const i = nearestIndex(S.src, t);
    if (i < 0) { tooltip.hidden = true; return; }
    const rows = [];
    const head = span("tt-time", "");
    const rel = S.src.t(i) - win.ref;
    head.textContent = (S.mode === "live" ? "pred " + fmt(-rel, 3) + " s" :
      (S.trig != null ? "od zmeny " : "") + fmt(rel, 4) + " s");
    rows.push(head);
    PANES.forEach((p, pi) => {
      if (pi) { const sep = document.createElement("div"); sep.className = "tt-sep"; rows.push(sep); }
      for (const c of p.series) {
        const row = document.createElement("div");
        row.className = "tt-row";
        const key = document.createElement("i");
        key.className = "key " + CH[c].key;
        const v = S.src.v(c, i);
        const b = document.createElement("b");
        b.textContent = fmt(v, CH[c].d) + " " + CH[c].unit;
        row.append(key, span("lbl", CH[c].name), b);
        rows.push(row);
      }
    });
    const lat = S.src.v("lat", i);
    const row = document.createElement("div");
    row.className = "tt-row";
    const b = document.createElement("b");
    b.textContent = fmt(lat, 3) + " ms";
    row.append(document.createElement("i"), span("lbl", CH.lat.name), b);
    rows.push(row);
    tooltip.replaceChildren(...rows);
    tooltip.hidden = false;
    const host = $("panes").getBoundingClientRect();
    const tw = tooltip.offsetWidth, th = tooltip.offsetHeight;
    const hx = S.hoverX + (S.hoverOffset || 0);
    let x = hx + 18;
    if (x + tw > host.width - 8) x = hx - tw - 18;
    let y = S.hoverY - th / 2;
    y = Math.max(4, Math.min(host.height - th - 4, y));
    tooltip.style.transform = `translate(${Math.round(x)}px, ${Math.round(y)}px)`;
  }

  // ---------- statistika okna ----------
  function computeStats(win) {
    if (!win) return null;
    const src = S.src;
    const i0 = lowerBound(src, win.t0), i1 = lowerBound(src, win.t1);
    const out = {};
    for (const c of TABLE_ROWS) {
      let n = 0, sum = 0, sq = 0, mn = Infinity, mx = -Infinity, last = NaN;
      const lat = c === "lat" ? [] : null;
      for (let i = i0; i < i1; i++) {
        const v = src.v(c, i);
        if (!Number.isFinite(v)) continue;
        n++; sum += v; sq += v * v; last = v;
        if (v < mn) mn = v;
        if (v > mx) mx = v;
        if (lat) lat.push(v);
      }
      const s = { n, last, mean: n ? sum / n : NaN, rms: n ? Math.sqrt(sq / n) : NaN, min: n ? mn : NaN, max: n ? mx : NaN };
      if (lat && lat.length) {
        lat.sort((a, b) => a - b);
        s.p50 = lat[Math.floor(0.5 * (lat.length - 1))];
        s.p99 = lat[Math.floor(0.99 * (lat.length - 1))];
      }
      out[c] = s;
    }
    return out;
  }

  function renderStats() {
    const win = currentWindow(performance.now());
    const st = computeStats(win);
    S.stats = st;
    const winSpan = win ? win.t1 - win.t0 : S.span;
    $("measWin").textContent = (S.mode === "live" ? "posledných " : "zobrazené okno ") + fmt(winSpan, winSpan < 1 ? 2 : 1) + " s";
    const body = $("measBody");
    const rows = TABLE_ROWS.map((c) => {
      const s = st ? st[c] : null;
      const tr = document.createElement("tr");
      const name = document.createElement("td");
      if (CH[c].key) { const k = document.createElement("i"); k.className = "key " + CH[c].key; name.append(k); }
      else { const k = document.createElement("i"); k.className = "key"; k.style.visibility = "hidden"; name.append(k); }
      name.append(span("", CH[c].short + " "), span("unit", CH[c].unit));
      tr.append(name);
      for (const f of ["last", "mean", "min", "max"]) {
        const td = document.createElement("td");
        td.textContent = s ? fmtc(s[f], CH[c].dt) : "–";
        tr.append(td);
      }
      return tr;
    });
    body.replaceChildren(...rows);

    const e = st && st.e;
    if (e && e.n > 10) {
      $("heroErr").replaceChildren(document.createTextNode(fmt(e.rms, 2)), span("u", "°"));
      $("heroErrSub").textContent = `max |e| ${fmt(Math.max(Math.abs(e.min), Math.abs(e.max)), 2)}° · priemer ${fmt(e.mean, 2)}°`;
    } else {
      $("heroErr").replaceChildren(span("none", "–"));
      $("heroErrSub").textContent = "Doska 2 práve nesleduje motor 1";
    }
    const lat = st && st.lat;
    const sk = st && st.skew;
    $("nLat").textContent = lat && lat.n ? `${fmt(lat.p50, 3)} / ${fmt(lat.p99, 3)} ms` : "–";
    $("nLatMax").textContent = lat && lat.n ? `${fmt(lat.max, 3)} ms` : "–";
    $("nSkew").textContent = sk && sk.n ? `${fmt(sk.rms, 1)} / ${fmt(Math.max(Math.abs(sk.min), Math.abs(sk.max)), 1)} µs` : "–";
    $("hdrLat").textContent = lat && lat.n ? `${fmt(lat.p50, 3)} ms` : "–";
    $("hdrSkew").textContent = sk && sk.n ? `${fmt(sk.rms, 1)} µs` : "–";
  }

  // ---------- vykreslovanie ----------
  let lastFrame = performance.now();
  function frame(now) {
    const dt = Math.min(0.2, (now - lastFrame) / 1000);
    if (S.mode === "live" || S.dirty || S.hoverX != null) {
      lastFrame = now;
      const win = currentWindow(now);
      panes.forEach((p, i) => drawPane(p, win, i === panes.length - 1, dt));
      updateTooltip(win);
      S.dirty = false;
      $("emptyState").hidden = S.src.count > 0;
    }
    requestAnimationFrame(frame);
  }

  // ---------- rezimy osciloskopu ----------
  function setRunButtons() {
    for (const b of document.querySelectorAll("[data-run]")) {
      const on = (b.dataset.run === "live") === (S.mode === "live");
      b.setAttribute("aria-pressed", String(on));
    }
    const info = $("scopeInfo");
    info.classList.toggle("armed", S.armed || S.pendingTrig != null);
    if (S.pendingTrig != null) info.textContent = "Zmena zachytená, dopĺňam záznam…";
    else if (S.armed) info.textContent = "Čakám na zmenu žiadanej rýchlosti…";
    else if (S.mode === "live") info.textContent = `Živý obraz · ${LIVE_HZ} Hz`;
    else if (S.mode === "capture") info.textContent = (S.trigText || "Zachytené") + " · plné rozlíšenie";
    else info.textContent = "Pozastavené";
    info.title = S.mode === "live" ? "" : "Koliesko myši: zoom, ťahanie: posun, dvojklik: celé okno";
  }
  function goLive() {
    S.mode = "live";
    S.src = live;
    S.view = S.full = null;
    S.trig = null;
    S.trigText = "";
    for (const p of panes) p.disp = null;
    setRunButtons();
  }
  function goHold() {
    if (S.mode !== "live") return;
    const win = currentWindow(performance.now());
    if (!win) return;
    S.src = live.snapshot();
    S.mode = "hold";
    S.view = { t0: win.t0, t1: win.t1 };
    S.full = { ...S.view };
    S.dirty = true;
    setRunButtons();
  }
  async function capture(seconds, trig) {
    try {
      const r = await fetch(`/api/capture?s=${encodeURIComponent(seconds.toFixed(2))}`, { credentials: "same-origin" });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const cap = await r.json();
      if (!cap.t || !cap.t.length) { toast("Zatiaľ nie sú dáta na zachytenie."); return; }
      const src = ArraySrc.fromCapture(cap);
      S.src = src;
      S.mode = "capture";
      if (trig != null) {
        S.trig = trig;
        S.view = { t0: trig - 0.25 * S.span, t1: trig + 0.75 * S.span };
      } else {
        S.trig = null;
        S.trigText = "";
        S.view = { t0: src.lastT - S.span, t1: src.lastT };
      }
      S.full = { ...S.view };
      for (const p of panes) p.disp = null;
      S.dirty = true;
      setRunButtons();
      renderStats();
    } catch (err) {
      toast("Zachytenie zlyhalo: " + err.message);
    }
  }

  // ---------- SSE ----------
  function onChunk(d) {
    if (!d || !d.t || !d.t.length) return;
    if (S.armed && S.mode === "live") {
      for (let j = 0; j < d.t.length; j++) {
        const w = d.wref[j];
        if (w == null) continue;
        if (Number.isFinite(S.lastWref) && Math.abs(w - S.lastWref) > 1e-3) {
          S.armed = false;
          S.pendingTrig = d.t[j - 1 >= 0 ? j - 1 : j];
          S.trigText = `Zmena z ${fmt(S.lastWref, 0)} ot/min`;
          $("trigChk").checked = false;
          setRunButtons();
          break;
        }
        S.lastWref = w;
      }
    } else if (d.wref) {
      for (let j = d.wref.length - 1; j >= 0; j--) if (d.wref[j] != null) { S.lastWref = d.wref[j]; break; }
    }
    live.push(d);
    S.lastArrival = performance.now();
    if (S.pendingTrig != null && live.lastT >= S.pendingTrig + 0.75 * S.span) {
      const tt = S.pendingTrig;
      S.pendingTrig = null;
      const need = (live.lastT - tt) + 0.25 * S.span + CAPTURE_MARGIN_S;
      capture(Math.min(30, need), tt);
    }
  }

  function connect() {
    const es = new EventSource("/api/stream");
    es.onopen = () => { S.connected = true; renderConn(); };
    es.onerror = () => { S.connected = false; renderConn(); };
    es.onmessage = (ev) => {
      let m;
      try { m = JSON.parse(ev.data); } catch { return; }
      if (m.hello) $("eventList").replaceChildren();
      if (m.data) onChunk(m.data);
      if (m.status) renderStatus(m.status);
      if (m.events && m.events.length) renderEvents(m.events);
    };
  }

  // ---------- stav a ovladanie ----------
  function setPill(el, sev, key, val) {
    el.className = "pill " + sev;
    el.replaceChildren(icon(sev), span("k", key), span("v", val));
  }
  function setBadge(el, sev, text) {
    el.className = "badge " + sev;
    el.replaceChildren(icon(sev), document.createTextNode(text));
  }
  function renderConn() {
    setPill($("pillConn"), S.connected ? "good" : "critical", "Server", S.connected ? "Pripojený" : "Odpojený");
  }
  function hz(v) { return v ? (v >= 1000 ? fmt(v / 1000, v % 1000 ? 1 : 0) + " kHz" : fmt(v, 0) + " Hz") : "–"; }

  let limitsKey = "";
  function renderStatus(st) {
    S.status = st;
    $("modeChip").textContent = st.mode === "board" ? "Doska · reálne motory" : "Demo · simulácia";
    const [txSev, txText] = TX_STATES[st.tx.state] || ["neutral", st.tx.state];
    const [rxSev, rxText] = RX_STATES[st.rx.state] || ["neutral", st.rx.state];
    setPill($("pillTx"), txSev, "Doska 1", txText);
    setPill($("pillRx"), rxSev, "Doska 2", rxText);
    setBadge($("txBadge"), txSev, txText);
    setBadge($("rxBadge"), rxSev, rxText);
    $("hdrLoss").textContent = st.rx.lost == null ? "–" : fmt(st.rx.lost, 0);

    const running = st.tx.state === "RUN" || st.tx.state === "STARTING";
    const en = $("enableBtn");
    en.disabled = st.tx.state === "STOPPING";
    en.textContent = st.tx.state === "STOPPING" ? "Vypína sa…" : running ? "Vypnúť pohon" : "Zapnúť pohon";
    en.classList.toggle("primary", !running);
    for (const id of ["spInput", "spApply", "spSlider"]) $(id).disabled = !running;
    for (const b of document.querySelectorAll("#presets button")) b.disabled = !running;

    showFault($("txFault"), st.tx.state === "FAULT" ? st.tx.fault : "");
    showFault($("rxFault"), st.rx.state === "FAULT" ? st.rx.fault : "");
    $("fSet").textContent = running ? `${fmt(st.tx.rpm_set, 0)} ot/min` : "–";
    $("fRamp").textContent = `${fmt(st.limits.ramp_rpm_s, 0)} ot/min/s`;
    $("fTxCtrl").textContent = st.tx.ctrl ? `${st.tx.ctrl} · ${hz(st.tx.rate_hz)}` : "–";
    $("fRxCtrl").textContent = st.rx.ctrl ? `${st.rx.ctrl} · ${hz(st.rx.rate_hz)}` : "–";
    $("fRxLimit").textContent = st.rx.max_error_deg != null ? `${fmt(st.rx.max_error_deg, 0)}°` : "–";

    const tg = $("rxToggle");
    tg.disabled = st.rx.state === "OFFLINE";
    tg.textContent = st.rx.state === "OFF" ? "Zapnúť sledovanie" : "Uvoľniť motor 2";
    tg.dataset.cmd = st.rx.state === "OFF" ? "enable" : "disable";
    $("rxReset").disabled = st.rx.state !== "FAULT";

    $("nRx").textContent = st.rx.rx == null ? "–" : fmt(st.rx.rx, 0);
    $("nLost").textContent = st.rx.lost == null ? "–" : `${fmt(st.rx.lost, 0)} / ${fmt(st.rx.reordered, 0)}`;
    $("nOverruns").textContent = `${st.tx.overruns == null ? "–" : fmt(st.tx.overruns, 0)} / ${st.rx.overruns == null ? "–" : fmt(st.rx.overruns, 0)}`;
    const sh = st.tx.sample_hz || st.rx.sample_hz, rh = st.tx.rate_hz || st.rx.rate_hz;
    $("nRates").textContent = sh || rh ? `${hz(sh)} / ${hz(rh)}` : "–";

    const key = String(st.limits.max_rpm);
    if (key !== limitsKey) {
      limitsKey = key;
      const m = st.limits.max_rpm;
      const sl = $("spSlider");
      sl.min = String(-m); sl.max = String(m);
      $("rangeMin").textContent = fmt(-m, 0);
      $("rangeMax").textContent = fmt(m, 0);
      $("spInput").min = String(-m); $("spInput").max = String(m);
      for (const b of document.querySelectorAll("#presets button")) b.hidden = Math.abs(+b.dataset.rpm) > m;
    }
    if (!running && document.activeElement !== $("spInput")) { $("spInput").value = "0"; $("spSlider").value = "0"; }
    updatePending();
  }
  function showFault(el, text) {
    el.hidden = !text;
    if (text) el.replaceChildren(icon("critical"), span("", text));
  }
  function updatePending() {
    const st = S.status;
    const active = st && (st.tx.state === "RUN" || st.tx.state === "STARTING") ? st.tx.rpm_set : null;
    const v = parseFloat($("spInput").value);
    $("spPending").hidden = active == null || !Number.isFinite(v) || Math.abs(v - active) < 0.5;
  }

  function renderEvents(evs) {
    const list = $("eventList");
    for (const e of evs) {
      const li = document.createElement("li");
      const t = document.createElement("time");
      t.textContent = e.t;
      li.append(t, icon(EVENT_SEV[e.level] || "info"), span("", e.text));
      list.prepend(li);
    }
    while (list.children.length > 200) list.lastChild.remove();
  }

  let toastTimer = null;
  function toast(text) {
    const el = $("toast");
    el.textContent = text;
    el.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { el.hidden = true; }, 3500);
  }

  async function post(path, body) {
    try {
      const r = await fetch(path, {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}),
      });
      const j = await r.json().catch(() => ({}));
      if (!r.ok || !j.ok) { toast(j.error || `Chyba HTTP ${r.status}`); return null; }
      return j;
    } catch (err) {
      toast("Server nedostupný: " + err.message);
      return null;
    }
  }

  function clampRpm(v) {
    const m = S.status ? S.status.limits.max_rpm : 500;
    return Math.max(-m, Math.min(m, v));
  }
  async function applySetpoint(v) {
    if (!Number.isFinite(v)) { toast("Zadaj číslo v ot/min."); return; }
    v = clampRpm(Math.round(v));
    $("spInput").value = String(v);
    $("spSlider").value = String(v);
    if (await post("/api/setpoint", { rpm: v })) updatePending();
  }

  // ---------- udalosti UI ----------
  $("enableBtn").addEventListener("click", () => {
    const st = S.status;
    const running = st && (st.tx.state === "RUN" || st.tx.state === "STARTING");
    post("/api/enable", { on: !running });
  });
  $("estopBtn").addEventListener("click", () => { post("/api/estop", {}); toast("STOP odoslaný"); });
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") { ev.preventDefault(); post("/api/estop", {}); toast("STOP odoslaný (Esc)"); }
  });
  $("spApply").addEventListener("click", () => applySetpoint(parseFloat($("spInput").value)));
  $("spInput").addEventListener("keydown", (ev) => { if (ev.key === "Enter") applySetpoint(parseFloat($("spInput").value)); });
  $("spInput").addEventListener("input", () => {
    const v = parseFloat($("spInput").value);
    if (Number.isFinite(v)) $("spSlider").value = String(clampRpm(v));
    updatePending();
  });
  $("spSlider").addEventListener("input", () => { $("spInput").value = $("spSlider").value; updatePending(); });
  for (const b of document.querySelectorAll("#presets button")) {
    b.addEventListener("click", () => applySetpoint(+b.dataset.rpm));
  }
  $("rxToggle").addEventListener("click", (ev) => post("/api/rx", { cmd: ev.currentTarget.dataset.cmd || "disable" }));
  $("rxReset").addEventListener("click", () => post("/api/rx", { cmd: "reset" }));

  for (const b of document.querySelectorAll("[data-run]")) {
    b.addEventListener("click", () => {
      S.armed = false; S.pendingTrig = null; $("trigChk").checked = false;
      if (b.dataset.run === "live") goLive(); else goHold();
      setRunButtons();
    });
  }
  for (const b of document.querySelectorAll("[data-span]")) {
    b.addEventListener("click", () => {
      S.span = +b.dataset.span;
      for (const o of document.querySelectorAll("[data-span]")) o.setAttribute("aria-pressed", String(o === b));
      if (S.mode !== "live" && S.view) {
        const c = S.trig != null ? S.trig : S.view.t1;
        S.view = S.trig != null ? { t0: c - 0.25 * S.span, t1: c + 0.75 * S.span } : { t0: c - S.span, t1: c };
      }
      for (const p of panes) p.disp = null;
      S.dirty = true;
      renderStats();
    });
  }
  $("trigChk").addEventListener("change", (ev) => {
    S.armed = ev.target.checked;
    S.pendingTrig = null;
    if (S.armed && S.mode !== "live") goLive();
    setRunButtons();
  });
  $("captureBtn").addEventListener("click", () => {
    S.armed = false; S.pendingTrig = null; $("trigChk").checked = false;
    capture(S.span, null);
  });
  $("csvBtn").addEventListener("click", exportCsv);
  for (const b of document.querySelectorAll(".legend button")) {
    b.addEventListener("click", () => {
      const c = b.dataset.series;
      S.enabled[c] = !S.enabled[c];
      b.setAttribute("aria-pressed", String(S.enabled[c]));
      S.dirty = true;
    });
  }

  // kurzor, zoom a posun nad grafmi
  const panesEl = $("panes");
  function localXY(ev) {
    const r = panes[0].canvas.getBoundingClientRect();
    const host = panesEl.getBoundingClientRect();
    S.hoverOffset = r.left - host.left;
    return { x: ev.clientX - r.left, y: ev.clientY - host.top };
  }
  panesEl.addEventListener("pointermove", (ev) => {
    const { x, y } = localXY(ev);
    if (S.drag && S.view) {
      const pw = panes[0].w - M.L - M.R;
      const dt = ((x - S.drag.x) / pw) * (S.drag.view.t1 - S.drag.view.t0);
      S.view = { t0: S.drag.view.t0 - dt, t1: S.drag.view.t1 - dt };
    }
    S.hoverX = x; S.hoverY = y; S.dirty = true;
  });
  panesEl.addEventListener("pointerleave", () => { S.hoverX = null; S.drag = null; S.dirty = true; tooltip.hidden = true; });
  panesEl.addEventListener("pointerdown", (ev) => {
    if (S.mode === "live" || !S.view) return;
    S.drag = { x: localXY(ev).x, view: { ...S.view } };
    panesEl.setPointerCapture(ev.pointerId);
  });
  panesEl.addEventListener("pointerup", () => { if (S.drag) { S.drag = null; renderStats(); } });
  panesEl.addEventListener("wheel", (ev) => {
    if (S.mode === "live" || !S.view) return;
    ev.preventDefault();
    const pw = panes[0].w - M.L - M.R;
    const { x } = localXY(ev);
    const f = Math.exp(ev.deltaY * 0.0015);
    const tc = S.view.t0 + ((x - M.L) / pw) * (S.view.t1 - S.view.t0);
    let t0 = tc - (tc - S.view.t0) * f, t1 = tc + (S.view.t1 - tc) * f;
    if (t1 - t0 < 0.005) return;
    S.view = { t0, t1 };
    for (const p of panes) p.disp = null;
    S.dirty = true;
    clearTimeout(S.wheelTimer);
    S.wheelTimer = setTimeout(renderStats, 150);
  }, { passive: false });
  panesEl.addEventListener("dblclick", () => {
    if (S.mode === "live" || !S.full) return;
    S.view = { ...S.full };
    for (const p of panes) p.disp = null;
    S.dirty = true;
    renderStats();
  });

  function exportCsv() {
    const win = currentWindow(performance.now());
    if (!win || !S.src.count) { toast("Nie sú dáta na export."); return; }
    const src = S.src;
    const i0 = lowerBound(src, win.t0), i1 = lowerBound(src, win.t1);
    const names = ["t_s", "rpm_ref", "speed1_rpm", "speed2_rpm", "sync_err_deg", "u1_v", "u2_v", "sample_skew_us", "lat_ms", "state2"];
    const lines = [names.join(",")];
    for (let i = i0; i < i1; i++) {
      const vals = [(src.t(i) - win.ref).toFixed(4)];
      for (const c of COLS) { const v = src.v(c, i); vals.push(Number.isFinite(v) ? String(+v.toFixed(5)) : ""); }
      lines.push(vals.join(","));
    }
    const blob = new Blob([lines.join("\n") + "\n"], { type: "text/csv" });
    const a = document.createElement("a");
    const stamp = new Date().toISOString().replace(/[:T]/g, "-").slice(0, 19);
    a.href = URL.createObjectURL(blob);
    a.download = `kd240_${S.mode === "capture" ? "zachytenie_2kHz" : "okno_500Hz"}_${stamp}.csv`;
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 2000);
    toast(`Uložených ${i1 - i0} riadkov`);
  }

  // tema
  function applyTheme(t) {
    if (t === "light") document.documentElement.dataset.theme = "light";
    else delete document.documentElement.dataset.theme;
    readColors();
  }
  $("themeBtn").addEventListener("click", () => {
    const next = document.documentElement.dataset.theme === "light" ? "dark" : "light";
    try { localStorage.setItem("kd240-theme", next); } catch { /* bez ulozenia */ }
    applyTheme(next);
  });

  // start
  let saved = null;
  try { saved = localStorage.getItem("kd240-theme"); } catch { /* bez ulozenia */ }
  applyTheme(saved || "dark");
  renderConn();
  setPill($("pillTx"), "neutral", "Doska 1", "–");
  setPill($("pillRx"), "neutral", "Doska 2", "–");
  resize();
  setRunButtons();
  connect();
  setInterval(renderStats, 300);
  requestAnimationFrame(frame);
})();
