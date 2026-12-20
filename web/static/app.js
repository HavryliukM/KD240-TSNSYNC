/* KD240 TSN Sync: ovladanie pohonu, doladenie regulatorov a osciloskop (bez externych kniznic).
   Data: Server-Sent Events /api/stream, 20 sprav/s, kazda s novymi vzorkami v plnom rozliseni 2 kHz
   (stlpce float32 v base64). Prehliadac drzi poslednych 30 s, z nich kresli, pocita statistiky a
   vyhodnocuje odozvu na kazdu zmenu ziadanej rychlosti. Vsetok text z dat a zo servera ide do DOM cez textContent. */
"use strict";

(() => {
  const $ = (id) => document.getElementById(id);
  const COLS = ["wref", "w1", "w2", "e", "u1", "u2", "skew", "lat", "st2"];
  const KEEP_S = 30;            // kolko sekund drzi prehliadac v plnom rozliseni
  const STATS_MIN_S = 2;        // statistiky v zivom obraze aspon z poslednych 2 s
  const MIN_RPM_MS = 20;        // odchylka v ms (= uhol / rychlost) len nad touto rychlostou
  const STEP = { PRE: 0.1, SETTLE: 0.6, MIN_DELTA: 5, MAX_S: 12, SMOOTH_MS: 10, HOLD_MS: 5 };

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
  function fmtSigned(v, d) {
    if (!Number.isFinite(v)) return "–";
    return (v > 0.5 * 10 ** -d ? "+" : "") + fmt(v, d);
  }
  function decimalsOf(step) {
    const s = String(+step.toFixed(6));
    const i = s.indexOf(".");
    return i < 0 ? 0 : s.length - i - 1;
  }
  function niceStep(raw) {
    if (!(raw > 0)) return 1;
    const p = 10 ** Math.floor(Math.log10(raw));
    const n = raw / p;
    return (n <= 1 ? 1 : n <= 2 ? 2 : n <= 2.5 ? 2.5 : n <= 5 ? 5 : 10) * p;
  }
  // ms s rozumnym poctom desatinnych miest
  function fmtMs(v) {
    if (!Number.isFinite(v)) return "–";
    const a = Math.abs(v);
    return fmt(v, a >= 100 ? 0 : a >= 10 ? 1 : 2) + " ms";
  }

  // ---------- kanaly ----------
  const CH = {
    wref: { name: "Žiadaná", unit: "ot/min", d: 1, key: "ref", color: "--s-ref", width: 1.5, smooth: false },
    w1: { name: "Motor 1", unit: "ot/min", d: 1, key: "m1", color: "--s-m1", width: 2, smooth: true },
    w2: { name: "Motor 2", unit: "ot/min", d: 1, key: "m2", color: "--s-m2", width: 2, smooth: true },
    dw: { name: "Rozdiel M2 − M1", unit: "ot/min", d: 1, key: "err", color: "--s-err", width: 2, smooth: false },
    e: { name: "Odchýlka θ₂ − θ₁", unit: "°", d: 2, key: "err", color: "--s-err", width: 2, smooth: true },
    ems: { name: "Motor 2 voči motoru 1", unit: "ms", d: 2, key: "err", color: "--s-err", width: 2, smooth: false },
    lat: { name: "Latencia siete", unit: "ms", d: 3, key: "skew", color: "--s-skew", width: 2, smooth: false },
    skew: { name: "Posun vzoriek", unit: "µs", d: 1, key: "skew", color: "--s-skew", width: 2, smooth: false },
    u1: { name: "Vq motor 1", unit: "V", d: 3, key: "m1", color: "--s-m1", width: 2, smooth: true },
    u2: { name: "Vq motor 2", unit: "V", d: 3, key: "m2", color: "--s-m2", width: 2, smooth: true },
  };
  const PANES = [
    { id: "speed", series: () => (S.speedView === "diff" ? ["dw"] : ["wref", "w1", "w2"]),
      minSpan: () => (S.speedView === "diff" ? 10 : 20), zero: false, symmetric: false,
      sym: () => S.speedView === "diff", zeroFn: () => S.speedView === "diff" },
    { id: "err", series: () => [S.eunit === "ms" ? "ems" : "e"], minSpan: () => 2, zero: true, symmetric: true },
    { id: "timing", series: () => [S.timing], minSpan: () => (S.timing === "lat" ? 0.2 : 20),
      zero: true, symmetric: false, sym: () => S.timing === "skew" },
    { id: "volt", series: () => ["u1", "u2"], minSpan: () => 0.2, zero: true, symmetric: false,
      include: () => voltLimits() },          // limit napatia je vzdy v rozsahu: vidno rezervu

  ];

  const TX_STATES = {
    OFF: ["neutral", "Vypnutý"], STARTING: ["warning", "Štartuje"], RUN: ["good", "Beží"],
    STOPPING: ["neutral", "Vypína sa"], FAULT: ["critical", "Porucha"],
  };
  const RX_STATES = {
    OFFLINE: ["serious", "Bez spojenia"], WAIT: ["neutral", "Čaká na pakety"], RUN: ["good", "Sleduje"],
    OFF: ["neutral", "Uvoľnený"], FAULT: ["critical", "Porucha"],
  };
  const EVENT_SEV = { info: "info", good: "good", warn: "warning", critical: "critical" };

  // zosilnenia, ktore sa daju menit z dashboardu (kluce ako v TOML)
  const GAINS = {
    1: {
      section: "[speed_pi]", file: "config/board1.toml",
      help: "PI regulátor rýchlosti motora 1 (výstup napätie Vq). Väčšie Kp = rýchlejšia reakcia, Ki odstráni trvalú odchýlku.",
      rows: [
        { k: "kp_v_per_rpm", lbl: "Kp", unit: "V / (ot/min)", title: "Proporcionálne zosilnenie: napätie na 1 ot/min odchýlky rýchlosti" },
        { k: "ki_v_per_rpm_s", lbl: "Ki", unit: "V / (ot/min · s)", title: "Integračné zosilnenie: dotiahne trvalú odchýlku rýchlosti" },
        { k: "kff_v_per_rpm", lbl: "Kff", unit: "V / (ot/min)", title: "Dopredná väzba: napätie potrebné pre žiadanú rýchlosť" },
        { k: "kfc_v", lbl: "Trenie", unit: "V", title: "Kompenzácia suchého trenia v smere otáčania" },
      ],
    },
    2: {
      section: "[receiver.voltage_pd]", file: "config/board2.toml",
      help: "PD regulátor polohy motora 2 (sleduje motor 1). Kp, Kd a Ki prejdú kontrolou stability, nestabilné hodnoty doska 2 odmietne.",
      rows: [
        { k: "kp_v_per_deg", lbl: "Kp", unit: "V / °", title: "Napätie na 1° odchýlky polohy" },
        { k: "kd_v_per_dps", lbl: "Kd", unit: "V / (°/s)", title: "Tlmenie: napätie na rozdiel rýchlostí motorov" },
        { k: "ki_v_per_deg_s", lbl: "Ki", unit: "V / (° · s)", title: "Integračné zosilnenie: dotiahne trvalú odchýlku polohy" },
        { k: "kff_v_per_dps", lbl: "Kff", unit: "V / (°/s)", title: "Dopredná väzba na rýchlosť motora 1" },
        { k: "kaff_v_per_dps2", lbl: "Kaff", unit: "V / (°/s²)", title: "Dopredná väzba na zrýchlenie (rampy žiadanej rýchlosti)" },
        { k: "kfc_v", lbl: "Trenie", unit: "V", title: "Kompenzácia suchého trenia v smere otáčania" },
      ],
    },
  };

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
  function valueWithUnit(el, text, unit) {
    el.replaceChildren(document.createTextNode(text), span("u", unit));
  }

  // ---------- data ----------
  // Linearny buffer (suvisle polia, aby sa dalo kreslit bez modula); ked sa zaplni, starsia polovica sa zahodi.
  class Buf {
    constructor(hz) {
      this.hz = hz;
      this.dt = 1 / hz;
      this.cap = Math.ceil(KEEP_S * hz);
      this.T = new Float64Array(2 * this.cap);
      this.C = {};
      for (const c of COLS) this.C[c] = new Float32Array(2 * this.cap);
      this.count = 0;
      this.epoch = 0;
    }
    clear() { this.count = 0; this.epoch++; }
    get lastT() { return this.count ? this.T[this.count - 1] : NaN; }
    append(t0, dk, cols, n) {
      if (this.count && t0 < this.lastT - 0.5) this.clear();      // server zacal novy cas
      if (this.count + n > 2 * this.cap) {
        const shift = this.count + n - this.cap;
        this.T.copyWithin(0, shift, this.count);
        for (const c of COLS) this.C[c].copyWithin(0, shift, this.count);
        this.count -= shift;
      }
      const base = this.count;
      for (let j = 0; j < n; j++) this.T[base + j] = t0 + dk[j] * this.dt;
      for (const c of COLS) this.C[c].set(cols[c], base);
      this.count += n;
      return base;
    }
    slice(i0, i1) {
      const C = {};
      for (const c of COLS) C[c] = this.C[c].slice(i0, i1);
      return new Src(this.T.slice(i0, i1), C, this.dt);
    }
  }
  class Src {
    constructor(T, C, dt) { this.T = T; this.C = C; this.dt = dt; this.count = T.length; }
    get lastT() { return this.count ? this.T[this.count - 1] : NaN; }
  }
  function lowerBound(src, t) {
    let lo = 0, hi = src.count;
    const T = src.T;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (T[mid] < t) lo = mid + 1; else hi = mid;
    }
    return lo;
  }
  function b64bytes(s) {
    const bin = atob(s);
    const u8 = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) u8[i] = bin.charCodeAt(i);
    return u8.buffer;
  }

  // centrovany klzavy priemer (bez casoveho posunu), NaN sa preskakuju
  const scratch = new Map();
  function scratchArr(name, Type, n) {
    let a = scratch.get(name);
    if (!a || a.length < n || !(a instanceof Type)) { a = new Type(Math.max(n, 1024)); scratch.set(name, a); }
    return a;
  }
  function movAvg(a, W, out) {
    const n = a.length, h = W >> 1;
    const ps = scratchArr("ps", Float64Array, n + 1), pc = scratchArr("pc", Int32Array, n + 1);
    ps[0] = 0; pc[0] = 0;
    for (let i = 0; i < n; i++) {
      const v = a[i];
      const ok = v === v;
      ps[i + 1] = ps[i] + (ok ? v : 0);
      pc[i + 1] = pc[i] + (ok ? 1 : 0);
    }
    for (let i = 0; i < n; i++) {
      if (a[i] !== a[i]) { out[i] = NaN; continue; }
      const lo = i - h < 0 ? 0 : i - h, hi = i + h + 1 > n ? n : i + h + 1;
      const c = pc[hi] - pc[lo];
      out[i] = c ? (ps[hi] - ps[lo]) / c : NaN;
    }
    return out;
  }
  const oddWin = (ms, hz) => Math.max(1, Math.round((ms / 1000) * hz)) | 1;

  // ---------- stav ----------
  let live = null;
  const S = {
    mode: "live",            // live | hold | step
    span: 1,
    view: null,              // {t0, t1} pre hold/step
    full: null,
    ref: 0,                  // cas "0" na osi v hold/step
    src: null,
    enabled: Object.fromEntries(Object.keys(CH).map((c) => [c, true])),
    smoothMs: 10,
    sweep: true,             // zivy obraz: prekreslovanie na pevnej osi (osciloskop) alebo posuvanie
    eunit: "deg",
    timing: "lat",
    status: null,
    connected: false,
    lastArrival: 0,
    g: 1,
    det: { prev: NaN, start: null, v0: NaN, lastChange: 0, lastValid: -Infinity },
    lastStep: null,
    history: [],
    speedView: "abs",        // graf otacok: "abs" = zadana a oba motory, "diff" = rozdiel M2 - M1             // poslednych HIST_N vyhodnotenych zmien (najnovsia prva)
    shownStep: null,
    cursors: [],
    hoverX: null,
    drag: null,
    dirty: true,
    tuneBoard: 1,
    tuneDirty: { 1: {}, 2: {} },
  };
  let colors = {};
  function readColors() {
    const cs = getComputedStyle(document.documentElement);
    const g = (n) => cs.getPropertyValue(n).trim();
    colors = {
      surface: g("--surface"), grid: g("--grid"), axis: g("--axis"), text: g("--text"),
      text2: g("--text-2"), text3: g("--text-3"), wash: g("--neutral-wash"), critical: g("--critical"),
    };
    for (const c of Object.values(CH)) if (c.color) c.stroke = g(c.color);
    S.dirty = true;
  }

  // limity zo stavu dosiek: napatie oboch regulatorov a limit odchylky (porucha)
  function voltLimits() {
    const st = S.status;
    if (!st) return [];
    const m = Math.max(st.tx.u_limit || 0, st.rx.u_limit || 0);
    return m > 0 ? [m, -m] : [];
  }
  function errLimits() {
    const m = S.status && S.status.rx.max_error_deg;
    return m ? [m, -m] : [];
  }

  // ---------- data pre jeden snimok ----------
  // Vypocita zobrazene hodnoty (surove, vyhladene alebo odvodene) pre rozsah okna s okrajom na vyhladenie.
  function frameData(src, t0, t1) {
    const hz = 1 / src.dt;
    const W = S.smoothMs > 0 ? oddWin(S.smoothMs, hz) : 1;
    const Wdiv = oddWin(Math.max(S.smoothMs, 10), hz);      // rychlost na prepocet uhla na cas: vzdy aspon 10 ms
    const pad = Math.max(W, Wdiv) + 2;
    const i0 = Math.max(0, lowerBound(src, t0) - pad);
    const i1 = Math.min(src.count, lowerBound(src, t1) + pad);
    const n = Math.max(0, i1 - i0);
    const cache = new Map();
    const fd = {
      src, i0, i1, n, T: src.T.subarray(i0, i1),
      v0: Math.max(0, lowerBound(src, t0) - 1) - i0, v1: Math.min(src.count, lowerBound(src, t1) + 1) - i0,
      get(c) {
        let a = cache.get(c);
        if (a) return a;
        if (c === "dw") {
          const a1 = fd.get("w1"), a2 = fd.get("w2");
          a = scratchArr("dw", Float32Array, n).subarray(0, n);
          for (let i = 0; i < n; i++) a[i] = a2[i] - a1[i];
        } else if (c === "ems") {
          const e = fd.get("e");
          const w = movAvg(src.C.w1.subarray(i0, i1), Wdiv, scratchArr("w1div", Float32Array, n).subarray(0, n));
          a = scratchArr("ems", Float32Array, n).subarray(0, n);
          const k = S.g * 0.006;                               // ot/min -> stupne za ms
          for (let i = 0; i < n; i++) a[i] = Math.abs(w[i]) >= MIN_RPM_MS ? e[i] / (k * w[i]) : NaN;
        } else {
          const raw = src.C[c].subarray(i0, i1);
          a = CH[c].smooth && W > 1 ? movAvg(raw, W, scratchArr("sm_" + c, Float32Array, n).subarray(0, n)) : raw;
        }
        cache.set(c, a);
        return a;
      },
    };
    fd.v0 = Math.max(0, fd.v0);
    fd.v1 = Math.min(n, fd.v1);
    return fd;
  }

  // ---------- panely (canvas) ----------
  const dpr = () => window.devicePixelRatio || 1;
  const panes = PANES.map((p) => {
    const el = document.querySelector(`.pane[data-pane="${p.id}"]`);
    const canvas = el.querySelector("canvas");
    return { ...p, el, canvas, ctx: canvas.getContext("2d"), w: 0, h: 0, disp: null };
  });
  const M = { L: 60, R: 14, T: 6, B: 6, BX: 24 };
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

  // Plynuly cas zobrazenia: data chodia v davkach po 50 ms, obraz ide rovnomerne asi 80 ms za najnovsou vzorkou
  // a os sa neviaze na prichod davok (inak cisla na osi poskakuju).
  const DISP_DELAY_S = 0.08;
  const clock = { t: NaN, wall: 0 };
  function displayTime(now) {
    if (!live || !live.count) return NaN;
    const target = live.lastT - DISP_DELAY_S;
    if (!Number.isFinite(clock.t) || Math.abs(clock.t - target) > 0.5) {
      clock.t = target; clock.wall = now;
      return clock.t;
    }
    const el = Math.max(0, (now - clock.wall) / 1000);
    let t = clock.t + el;
    t += (target - t) * Math.min(1, el * 2);          // jemne dotiahnutie k datam (casova konstanta ~0,5 s)
    t = Math.max(clock.t, Math.min(t, live.lastT));   // len dopredu a nikdy za najnovsiu vzorku
    clock.t = t; clock.wall = now;
    return t;
  }

  function currentWindow(now) {
    if (S.mode === "live") {
      const td = displayTime(now);
      if (!Number.isFinite(td)) return null;
      if (S.sweep) {
        // ako osciloskop: os stoji (0 az sirka okna), stopa sa prekresluje zlava doprava cez starsiu
        const ws = Math.floor(td / S.span) * S.span;
        return { t0: ws, t1: ws + S.span, ref: ws, sweep: { cur: td, prev: ws - S.span }, d0: ws - S.span, d1: td };
      }
      return { t0: td - S.span, t1: td, ref: td };
    }
    if (!S.view) return null;
    return { t0: S.view.t0, t1: S.view.t1, ref: S.ref };
  }

  function targetRange(p, fd) {
    let lo = Infinity, hi = -Infinity;
    for (const c of p.series()) {
      if (!S.enabled[c]) continue;
      const a = fd.get(c);
      for (let i = fd.v0; i < fd.v1; i++) {
        const v = a[i];
        if (v < lo) lo = v;
        if (v > hi) hi = v;
      }
    }
    if (!Number.isFinite(lo)) return null;
    const sym = p.symmetric || (p.sym && p.sym());
    if (p.zero || (p.zeroFn && p.zeroFn())) { lo = Math.min(lo, 0); hi = Math.max(hi, 0); }
    if (p.include) for (const v of p.include()) { if (v < lo) lo = v; if (v > hi) hi = v; }
    if (sym) { const a = Math.max(Math.abs(lo), Math.abs(hi)); lo = -a; hi = a; }
    const ms = p.minSpan();
    if (hi - lo < ms) {
      const c = sym ? 0 : (hi + lo) / 2;
      lo = c - ms / 2; hi = c + ms / 2;
      if (p.zero && !sym && lo < 0 && (hi + lo) / 2 >= 0) { hi -= lo; lo = 0; }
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

  function drawSeries(ctx, fd, c, xOf, yOf, pw) {
    const ch = CH[c];
    const a = fd.get(c), T = fd.T;
    ctx.strokeStyle = ch.stroke;
    ctx.lineWidth = ch.width;
    ctx.lineJoin = "round";
    ctx.lineCap = "round";
    ctx.beginPath();
    const gap = fd.src.dt * 4.5;
    let pen = false;
    let prevT = -Infinity;
    const i0 = fd.v0, i1 = fd.v1;
    if (i1 - i0 <= pw * 2) {
      for (let i = i0; i < i1; i++) {
        const t = T[i], v = a[i];
        if (v !== v) { pen = false; prevT = t; continue; }
        if (t - prevT > gap) pen = false;
        const x = xOf(t), y = yOf(v);
        if (pen) ctx.lineTo(x, y); else ctx.moveTo(x, y);
        pen = true;
        prevT = t;
      }
    } else {
      // vela vzoriek na pixel: min/max kazdeho stlpca pixelov (spicky ostanu viditelne ako na osciloskope)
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
        const t = T[i], v = a[i];
        if (v !== v || t - prevT > gap) { flush(); pen = false; }
        prevT = t;
        if (v !== v) continue;
        const x = Math.floor(xOf(t));
        if (x !== col) { flush(); col = x; mn = mx = first = last = v; }
        else { if (v < mn) mn = v; if (v > mx) mx = v; last = v; }
      }
      flush();
    }
    ctx.stroke();
  }

  function nearestIndex(src, t) {
    if (!src || !src.count) return -1;
    let i = lowerBound(src, t);
    if (i >= src.count) i = src.count - 1;
    if (i > 0 && Math.abs(src.T[i - 1] - t) < Math.abs(src.T[i] - t)) i--;
    return Math.abs(src.T[i] - t) <= src.dt * 3 ? i : -1;
  }

  // casova os: v ms pri okne do 2,5 s, inak v s; 0 = najnovsia vzorka (zivy), zaciatok zmeny alebo zastavenie
  function timeAxis(win, pw) {
    const span = win.t1 - win.t0;
    const ms = span <= 2.5;
    const step = niceStep(span / Math.max(2, pw / 95));
    return { ms, step, d: decimalsOf(ms ? step * 1000 : step) };
  }
  function timeLabel(rel, ax) {
    if (Math.abs(rel) < ax.step * 1e-6) return S.mode === "step" ? "0 · zmena" : "0";
    return ax.ms ? fmt(rel * 1000, ax.d) + " ms" : fmt(rel, ax.d) + " s";
  }
  function relLabel(rel) {
    const a = Math.abs(rel);
    if (a < 2.5) return fmtSigned(rel * 1000, a < 0.1 ? 2 : 1) + " ms";
    return fmtSigned(rel, 3) + " s";
  }

  function drawPane(p, win, fd, isLast, dt) {
    const ctx = p.ctx;
    const r = dpr();
    ctx.setTransform(r, 0, 0, r, 0, 0);
    ctx.clearRect(0, 0, p.w, p.h);
    const B = isLast ? M.BX : M.B;
    const pw = p.w - M.L - M.R, ph = p.h - M.T - B;
    if (pw < 20 || ph < 12) return;
    ctx.fillStyle = colors.surface;
    ctx.fillRect(M.L, M.T, pw, ph);
    p.plot = { pw, ph };
    if (!win || !fd || !fd.n) return;
    const { t0, t1 } = win;
    const xOf = (t) => M.L + ((t - t0) / (t1 - t0)) * pw;
    const sw = win.sweep;
    const xPrev = sw ? (t) => M.L + ((t - sw.prev) / (t1 - t0)) * pw : null;
    const xCur = sw ? xOf(sw.cur) : 0;
    const GAP = 8;                                    // medzera medzi novou a starsou stopou
    const xAt = (t) => (sw && t < t0 ? xPrev(t) : xOf(t));
    const tAt = (x) => {
      const rel = ((x - M.L) / pw) * (t1 - t0);
      return sw && x > xCur ? sw.prev + rel : t0 + rel;
    };
    updateDisp(p, targetRange(p, fd), dt);
    const { lo, hi } = p.disp;
    const yOf = (v) => M.T + ((hi - v) / (hi - lo)) * ph;
    p.plot = { pw, ph, xOf, yOf, lo, hi, xAt, tAt };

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
    // mriezka X
    const ax = timeAxis(win, pw);
    ctx.textAlign = "center";
    ctx.textBaseline = "top";
    const k0 = Math.ceil((t0 - win.ref) / ax.step - 1e-9), k1 = Math.floor((t1 - win.ref) / ax.step + 1e-9);
    for (let k = k0; k <= k1; k++) {
      const t = win.ref + k * ax.step;
      const x = Math.round(xOf(t)) + 0.5;
      ctx.strokeStyle = k === 0 && S.mode === "step" ? colors.axis : colors.grid;
      ctx.beginPath(); ctx.moveTo(x, M.T); ctx.lineTo(x, M.T + ph); ctx.stroke();
      if (isLast) {
        ctx.fillStyle = colors.text2;
        ctx.fillText(timeLabel(k * ax.step, ax), Math.min(Math.max(x, M.L + 22), M.L + pw - 22), M.T + ph + 6);
      }
    }

    ctx.save();
    ctx.beginPath();
    ctx.rect(M.L, M.T, pw, ph);
    ctx.clip();
    // pasmo rozlisenia snimaca polohy (cele stupne) v grafe odchylky
    if (p.id === "err" && S.eunit === "deg") {
      ctx.fillStyle = colors.wash;
      const ya = yOf(0.5), yb = yOf(-0.5);
      ctx.fillRect(M.L, ya, pw, yb - ya);
    }
    const lim = p.id === "volt" ? voltLimits() : p.id === "err" && S.eunit === "deg" ? errLimits() : [];
    if (lim.length) {
      ctx.strokeStyle = colors.critical;
      ctx.lineWidth = 1;
      ctx.setLineDash([6, 4]);
      ctx.fillStyle = colors.text2;
      ctx.textAlign = "right";
      for (const v of lim) {
        if (v < lo || v > hi) continue;
        const y = Math.round(yOf(v)) + 0.5;
        ctx.beginPath(); ctx.moveTo(M.L, y); ctx.lineTo(M.L + pw, y); ctx.stroke();
        ctx.textBaseline = v > 0 ? "top" : "bottom";            // popis vo vnutri grafu
        ctx.fillText(`limit ${fmtSigned(v, p.id === "volt" ? 1 : 0)}${p.id === "volt" ? " V" : "°"}`, M.L + pw - 6, v > 0 ? y + 3 : y - 3);
      }
      ctx.setLineDash([]);
    }
    const st = S.mode === "step" ? S.shownStep : null;
    if (st && p.id === "speed") drawStepMarks(ctx, st, xOf, yOf, pw);
    if (sw) {
      ctx.save();
      ctx.beginPath(); ctx.rect(M.L, M.T, Math.max(0, xCur - M.L), ph); ctx.clip();
      for (const c of p.series()) if (S.enabled[c]) drawSeries(ctx, fd, c, xOf, yOf, pw);
      ctx.restore();
      ctx.save();
      ctx.beginPath(); ctx.rect(xCur + GAP, M.T, Math.max(0, M.L + pw - xCur - GAP), ph); ctx.clip();
      for (const c of p.series()) if (S.enabled[c]) drawSeries(ctx, fd, c, xPrev, yOf, pw);
      ctx.restore();
      ctx.strokeStyle = colors.axis;
      ctx.lineWidth = 1;
      const xc = Math.round(xCur) + 0.5;
      ctx.beginPath(); ctx.moveTo(xc, M.T); ctx.lineTo(xc, M.T + ph); ctx.stroke();
    } else {
      for (const c of p.series()) if (S.enabled[c]) drawSeries(ctx, fd, c, xOf, yOf, pw);
    }
    if (st && p.id === "speed") drawStepDots(ctx, st, xOf, yOf);
    // kurzory A/B
    S.cursors.forEach((tc, i) => {
      const x = Math.round(xOf(tc)) + 0.5;
      ctx.strokeStyle = colors.text;
      ctx.lineWidth = 1;
      ctx.setLineDash([4, 3]);
      ctx.beginPath(); ctx.moveTo(x, M.T); ctx.lineTo(x, M.T + ph); ctx.stroke();
      ctx.setLineDash([]);
      if (p.id === "speed") {
        ctx.fillStyle = colors.text;
        ctx.fillRect(x - 8, M.T, 16, 15);
        ctx.fillStyle = colors.surface;
        ctx.textAlign = "center";
        ctx.textBaseline = "top";
        ctx.font = "600 11px system-ui, 'Segoe UI', sans-serif";
        ctx.fillText(i ? "B" : "A", x, M.T + 2);
        ctx.font = "11px system-ui, 'Segoe UI', sans-serif";
      }
    });
    ctx.restore();

    if (p.id === "err" && S.eunit === "deg") {
      ctx.fillStyle = colors.text3;
      ctx.textAlign = "right";
      ctx.textBaseline = "bottom";
      ctx.fillText("±0,5° rozlíšenie snímača", M.L + pw - 6, Math.max(M.T + 12, yOf(0.5) - 2));
    }

    // kurzor mysi
    if (S.hoverX != null && S.hoverX >= M.L && S.hoverX <= M.L + pw) {
      const x = Math.round(S.hoverX) + 0.5;
      ctx.strokeStyle = colors.text3;
      ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(x, M.T); ctx.lineTo(x, M.T + ph); ctx.stroke();
      const t = tAt(S.hoverX);
      const i = nearestIndex(fd.src, t);
      const j = i - fd.i0;
      if (i >= 0 && j >= 0 && j < fd.n) {
        for (const c of p.series()) {
          if (!S.enabled[c]) continue;
          const v = fd.get(c)[j];
          if (!Number.isFinite(v) || v < lo || v > hi) continue;
          ctx.beginPath();
          ctx.arc(xAt(fd.T[j]), yOf(v), 4, 0, Math.PI * 2);
          ctx.fillStyle = CH[c].stroke;
          ctx.strokeStyle = colors.surface;
          ctx.lineWidth = 2;
          ctx.fill(); ctx.stroke();
        }
      }
    }
  }

  // znacky odozvy na zmenu: 50 % uroven, pasmo ustalenia a body prechodu 50 %
  function drawStepMarks(ctx, st, xOf, yOf, pw) {
    const r = st.res;
    const band = r.band;
    const yA = yOf(st.v1 + band), yB = yOf(st.v1 - band);
    ctx.fillStyle = colors.wash;
    ctx.fillRect(M.L, Math.min(yA, yB), pw, Math.abs(yB - yA));
    const y50 = Math.round(yOf(st.v0 + 0.5 * (st.v1 - st.v0))) + 0.5;
    ctx.strokeStyle = colors.axis;
    ctx.lineWidth = 1;
    ctx.setLineDash([5, 4]);
    ctx.beginPath(); ctx.moveTo(M.L, y50); ctx.lineTo(M.L + pw, y50); ctx.stroke();
    ctx.setLineDash([]);
  }
  function drawStepDots(ctx, st, xOf, yOf) {
    const r = st.res;
    const y50 = yOf(st.v0 + 0.5 * (st.v1 - st.v0));
    const pts = [["wref", r.ref.t50], ["w1", r.m1.t50], ["w2", r.m2.t50]];
    for (const [c, t] of pts) {
      if (!Number.isFinite(t) || !S.enabled[c]) continue;
      const x = xOf(st.start + t);
      ctx.beginPath();
      ctx.arc(x, y50, 5, 0, Math.PI * 2);
      ctx.fillStyle = CH[c].stroke;
      ctx.strokeStyle = colors.surface;
      ctx.lineWidth = 2;
      ctx.fill(); ctx.stroke();
    }
    // popis: o kolko motory prekrocili 50 % neskor nez ziadana
    ctx.font = "12px system-ui, 'Segoe UI', sans-serif";
    ctx.textAlign = "left";
    ctx.textBaseline = "top";
    let x = M.L + 8;
    const y = M.T + 6;
    const parts = [["", "50 % zmeny za žiadanou:  "], ["w1", "motor 1 " + fmtSigned(r.m1.lag * 1000, 1) + " ms"],
      ["", "   "], ["w2", "motor 2 " + fmtSigned(r.m2.lag * 1000, 1) + " ms"]];
    const wTot = parts.reduce((s, [, t]) => s + ctx.measureText(t).width + 0, 0) + 30;
    ctx.fillStyle = colors.surface;
    ctx.globalAlpha = 0.85;
    ctx.fillRect(x - 6, y - 3, wTot, 20);
    ctx.globalAlpha = 1;
    for (const [c, t] of parts) {
      if (c) {
        ctx.fillStyle = CH[c].stroke;
        ctx.fillRect(x, y + 6, 10, 2);
        x += 14;
      }
      ctx.fillStyle = c ? colors.text : colors.text2;
      ctx.fillText(t, x, y);
      x += ctx.measureText(t).width;
    }
  }

  // ---------- tooltip ----------
  const tooltip = $("tooltip");
  function updateTooltip(win, fd) {
    const first = panes[0];
    if (S.hoverX == null || !win || !fd || !first.plot) { tooltip.hidden = true; return; }
    const pw = first.plot.pw;
    if (S.hoverX < M.L || S.hoverX > M.L + pw) { tooltip.hidden = true; return; }
    if (!first.plot.tAt) { tooltip.hidden = true; return; }
    const t = first.plot.tAt(S.hoverX);
    const i = nearestIndex(fd.src, t);
    const j = i - fd.i0;
    if (i < 0 || j < 0 || j >= fd.n) { tooltip.hidden = true; return; }
    const rows = [];
    const sw = win.sweep;
    const rel = fd.T[j] - (sw && fd.T[j] < win.t0 ? sw.prev : win.ref);
    rows.push(span("tt-time", (sw ? fmtMs(rel * 1000) + " v okne" : relLabel(rel)) +
      (S.mode === "step" ? " od zmeny" : S.mode === "live" && !sw ? " (0 = teraz)" : "")));
    const groups = [["wref", "w1", "w2"], ["e", "ems"], [S.timing], ["u1", "u2"]];
    groups.forEach((g, gi) => {
      if (gi) { const sep = document.createElement("div"); sep.className = "tt-sep"; rows.push(sep); }
      for (const c of g) {
        const row = document.createElement("div");
        row.className = "tt-row";
        const key = document.createElement("i");
        key.className = "key " + CH[c].key;
        const b = document.createElement("b");
        b.textContent = fmt(fd.get(c)[j], CH[c].d) + " " + CH[c].unit;
        row.append(key, span("lbl", CH[c].name), b);
        rows.push(row);
      }
    });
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

  // ---------- statistiky synchronizacie ----------
  function statsWindow() {
    if (S.mode === "live") {
      if (!live || !live.count) return null;
      const span = Math.max(S.span, STATS_MIN_S);
      return { src: live, t0: live.lastT - span, t1: live.lastT + 1e-9, label: "posledné " + (span >= 1 ? fmt(span, 0) + " s" : fmt(span * 1000, 0) + " ms") };
    }
    if (!S.view || !S.src) return null;
    const span = S.view.t1 - S.view.t0;
    return { src: S.src, t0: S.view.t0, t1: S.view.t1, label: "zobrazené okno " + (span < 2.5 ? fmt(span * 1000, 0) + " ms" : fmt(span, 1) + " s") };
  }

  function computeStats(w) {
    const src = w.src;
    const i0 = lowerBound(src, w.t0), i1 = lowerBound(src, w.t1);
    const n = i1 - i0;
    if (n <= 0) return null;
    const hz = 1 / src.dt;
    const e = src.C.e.subarray(i0, i1);
    const w1 = movAvg(src.C.w1.subarray(i0, i1), oddWin(10, hz), scratchArr("st_w1", Float32Array, n).subarray(0, n));
    const k = S.g * 0.006;
    let en = 0, esq = 0, emax = 0, esum = 0, mn = 0, msum = 0, mmax = 0, wabs = 0, in1 = 0;
    const hist = new Array(HIST.n + 2).fill(0);           // + okrajove kose pod a nad rozsahom
    for (let i = 0; i < n; i++) {
      const v = e[i];
      if (v !== v) continue;
      en++; esq += v * v; esum += v;
      if (Math.abs(v) <= 1.0) in1++;
      const b = Math.floor((v - HIST.lo) / HIST.step);
      hist[b < 0 ? 0 : b >= HIST.n ? HIST.n + 1 : b + 1]++;
      if (Math.abs(v) > emax) emax = Math.abs(v);
      const w = w1[i];
      if (Math.abs(w) >= MIN_RPM_MS) {
        const m = v / (k * w);
        mn++; msum += m; wabs += Math.abs(w);
        if (Math.abs(m) > mmax) mmax = Math.abs(m);
      }
    }
    const lat = [];
    const L = src.C.lat, SK = src.C.skew;
    let sn = 0, ssq = 0, smax = 0;
    for (let i = i0; i < i1; i++) {
      const l = L[i];
      if (l === l && (i === i0 || l !== L[i - 1])) lat.push(l);          // jedna hodnota na paket
      const s = SK[i];
      if (s === s) { sn++; ssq += s * s; if (Math.abs(s) > smax) smax = Math.abs(s); }
    }
    lat.sort((a, b) => a - b);
    const q = (p) => lat[Math.min(lat.length - 1, Math.floor(p * (lat.length - 1) + 0.5))];
    return {
      en, erms: en ? Math.sqrt(esq / en) : NaN, emax, emean: en ? esum / en : NaN, hist, in1,
      mn, mmean: mn ? msum / mn : NaN, mmax, wmean: mn ? wabs / mn : NaN,
      latN: lat.length, lat50: lat.length ? q(0.5) : NaN, lat99: lat.length ? q(0.99) : NaN, latMax: lat.length ? lat[lat.length - 1] : NaN,
      sn, srms: sn ? Math.sqrt(ssq / sn) : NaN, smax,
    };
  }

  // histogram odchylky polohy v karte Synchronizacia: kose po 0,5 deg od -4 do +4 deg a okrajove
  const HIST = { lo: -4, step: 0.5, n: 16 };
  function drawHist(st) {
    const cv = $("histCanvas"), box = $("histBox");
    const ok = st && st.en > 20;
    box.hidden = !ok;
    if (!ok) return;
    const r = dpr(), W = cv.clientWidth, H = cv.clientHeight;
    if (cv.width !== Math.round(W * r) || cv.height !== Math.round(H * r)) { cv.width = Math.round(W * r); cv.height = Math.round(H * r); }
    const ctx = cv.getContext("2d");
    ctx.setTransform(r, 0, 0, r, 0, 0);
    ctx.clearRect(0, 0, W, H);
    const nb = HIST.n + 2, gap = 2, B = 14, bw = (W - gap * (nb - 1)) / nb;
    const max = Math.max(...st.hist);
    ctx.fillStyle = CH.e.stroke;
    st.hist.forEach((c, i) => {
      if (!c) return;
      const h = Math.max(1, (c / max) * (H - B - 2));
      const x = i * (bw + gap);
      ctx.globalAlpha = i === 0 || i === nb - 1 ? 0.5 : 1;     // okrajove kose (mimo ±4°) slabsie
      ctx.fillRect(x, H - B - h, bw, h);
    });
    ctx.globalAlpha = 1;
    ctx.fillStyle = colors.text2;
    ctx.font = "10.5px system-ui, 'Segoe UI', sans-serif";
    ctx.textBaseline = "bottom";
    ctx.textAlign = "center";
    for (const v of [-4, -2, 0, 2, 4]) {
      const x = (1 + (v - HIST.lo) / HIST.step) * (bw + gap) - gap / 2;
      ctx.fillText(`${v > 0 ? "+" : v < 0 ? "−" : ""}${Math.abs(v)}°`, Math.min(Math.max(x, 12), W - 12), H);
    }
    $("histNote").textContent = `${fmt((st.in1 / st.en) * 100, 0)} % vzoriek do ±1°`;
  }

  function renderStats() {
    const w = statsWindow();
    const st = w ? computeStats(w) : null;
    drawHist(st);
    $("measWin").textContent = w ? w.label : "–";
    if (st && st.en > 20) {
      valueWithUnit($("heroErr"), fmt(st.erms, 2), "°");
      $("heroErrSub").textContent = st.mn > 20
        ? `≈ ${fmtMs(st.erms / (0.006 * st.wmean))} pri ${fmt(st.wmean, 0)} ot/min · surové vzorky 2 kHz`
        : "surové vzorky 2 kHz · motory stoja";
      $("hdrErr").textContent = fmt(st.erms, 2) + "°";
      valueWithUnit($("kMax"), fmt(st.emax, 2), "°");
      $("kMaxSub").textContent = st.mn > 20 ? `≈ ${fmtMs(st.mmax)}` : "\u00a0";
    } else {
      $("heroErr").replaceChildren(span("none", "–"));
      $("heroErrSub").textContent = "Doska 2 práve nesleduje motor 1";
      $("hdrErr").textContent = "–";
      $("kMax").textContent = "–";
      $("kMaxSub").textContent = "\u00a0";
    }
    if (st && st.mn > 20) {
      valueWithUnit($("kLead"), fmtSigned(st.mmean, Math.abs(st.mmean) >= 10 ? 1 : 2), "ms");
      $("kLeadSub").textContent = Math.abs(st.mmean) < 0.05 ? "súbežne (priemer)" : st.mmean < 0 ? "zaostáva (priemer)" : "predbieha (priemer)";
    } else {
      $("kLead").textContent = "–";
      $("kLeadSub").textContent = st && st.en > 20 ? "len pri otáčaní" : "\u00a0";
    }
    if (st && st.latN) {
      valueWithUnit($("kLat"), fmt(st.lat50, 3), "ms");
      $("kLatSub").textContent = `p50 · p99 ${fmt(st.lat99, 2)} · max ${fmt(st.latMax, 2)}`;
      $("hdrLat").textContent = fmt(st.lat50, 3) + " ms";
    } else {
      $("kLat").textContent = "–"; $("kLatSub").textContent = "\u00a0"; $("hdrLat").textContent = "–";
    }
    if (st && st.sn) {
      valueWithUnit($("kSkew"), fmt(st.srms, 1), "µs");
      $("kSkewSub").textContent = `RMS · max ${fmt(st.smax, 0)} µs`;
    } else {
      $("kSkew").textContent = "–"; $("kSkewSub").textContent = "\u00a0";
    }
  }

  // ---------- odozva na zmenu ziadanej rychlosti ----------
  function detectSteps(buf, from) {
    const d = S.det, T = buf.T, W = buf.C.wref;
    for (let i = from; i < buf.count; i++) {
      const t = T[i], w = W[i];
      if (w !== w) {                     // chybajuca vzorka sendera: kratku medzeru preskoc, dlhu = sender vypnuty
        if (t - d.lastValid > 0.3) { d.prev = NaN; d.start = null; }
        continue;
      }
      d.lastValid = t;
      if (d.prev !== d.prev) { d.prev = w; continue; }
      if (Math.abs(w - d.prev) > 1e-3) {
        if (d.start == null) { d.start = i > 0 ? T[i - 1] : t; d.v0 = d.prev; }
        d.lastChange = t;
      } else if (d.start != null && t - d.lastChange >= STEP.SETTLE) {
        finalizeStep(buf, d.start, d.v0, w, t);
        d.start = null;
      }
      d.prev = w;
      if (d.start != null && t - d.start > STEP.MAX_S) d.start = null;
    }
  }

  function finalizeStep(buf, start, v0, v1, end) {
    if (Math.abs(v1 - v0) < STEP.MIN_DELTA) return;
    const i0 = lowerBound(buf, start - STEP.PRE), i1 = lowerBound(buf, end + 1e-9);
    if (i1 - i0 < 10) return;
    const src = buf.slice(i0, i1);
    const res = analyzeStep(src, start, v0, v1);
    S.lastStep = { src, start, end, v0, v1, res, when: new Date() };
    S.history.unshift(S.lastStep);
    if (S.history.length > HIST_N) S.history.length = HIST_N;
    renderStep();
    renderHistory();
    if ($("trigChk").checked) {
      $("trigChk").checked = false;
      showStep(S.lastStep);
    }
  }

  function analyzeStep(src, tS, v0, v1) {
    const n = src.count, hz = 1 / src.dt, T = src.T;
    const W = oddWin(STEP.SMOOTH_MS, hz);
    const sig = {
      ref: src.C.wref,
      m1: movAvg(src.C.w1, W, new Float32Array(n)),
      m2: movAvg(src.C.w2, W, new Float32Array(n)),
    };
    const D = v1 - v0, A = Math.abs(D), sg = Math.sign(D);
    const iS = lowerBound(src, tS);
    const hold = Math.max(1, Math.round((STEP.HOLD_MS / 1000) * hz));
    const band = Math.max(0.05 * A, 5);
    const prog = (a, i) => (a[i] - v0) * sg;               // postup zmeny v ot/min
    function cross(a, p) {
      const lvl = p * A;
      for (let i = Math.max(1, iS); i < n; i++) {
        if (!(prog(a, i) >= lvl)) continue;
        let ok = true;                                    // prechod musi trvat aspon HOLD_MS (sum)
        for (let j = i + 1; j < Math.min(n, i + hold); j++) if (!(prog(a, j) >= lvl)) { ok = false; break; }
        if (!ok) continue;
        const a0 = prog(a, i - 1), a1 = prog(a, i);
        const f = Number.isFinite(a0) && a1 !== a0 ? (lvl - a0) / (a1 - a0) : 1;
        return T[i - 1] + Math.min(1, Math.max(0, f)) * (T[i] - T[i - 1]) - tS;
      }
      return NaN;
    }
    function metrics(a, isRef) {
      const t10 = cross(a, 0.1), t50 = cross(a, 0.5), t90 = cross(a, 0.9);
      const out = { t10, t50, t90, rise: t90 - t10 };
      if (isRef) return out;
      let over = 0;
      const i50 = Number.isFinite(t50) ? lowerBound(src, tS + t50) : n;
      for (let i = i50; i < n; i++) { const v = (a[i] - v1) * sg; if (v > over) over = v; }
      out.over = (over / A) * 100;
      let last = -1;
      for (let i = iS; i < n; i++) if (!(Math.abs(a[i] - v1) <= band)) last = i;
      out.settle = last < 0 ? 0 : last >= n - hold ? NaN : T[last + 1] - tS;
      return out;
    }
    const ref = metrics(sig.ref, true), m1 = metrics(sig.m1), m2 = metrics(sig.m2);
    m1.lag = m1.t50 - ref.t50;
    m2.lag = m2.t50 - ref.t50;
    // odchylka polohy pocas zmeny
    const e = src.C.e, k = S.g * 0.006;
    let emax = 0, en = 0, mmax = 0, msum = 0, mn = 0;
    for (let i = iS; i < n; i++) {
      const v = e[i];
      if (v !== v) continue;
      en++;
      if (Math.abs(v) > emax) emax = Math.abs(v);
      const w = sig.m1[i];
      if (Math.abs(w) >= MIN_RPM_MS) {
        const m = v / (k * w);
        mn++; msum += m;
        if (Math.abs(m) > mmax) mmax = Math.abs(m);
      }
    }
    return {
      ref, m1, m2, band, m2m1: m2.t50 - m1.t50,
      emax: en ? emax : NaN, mmax: mn ? mmax : NaN, mmean: mn ? msum / mn : NaN,
      rampS: Number.isFinite(ref.t10) && Number.isFinite(ref.t90) ? (ref.t90 - ref.t10) / 0.8 : NaN,
    };
  }

  // posun motora 2 voci motoru 1 v ms: zaporny = zaostava
  function leadText(v) {
    if (!Number.isFinite(v)) return "–";
    const a = Math.abs(v), d = a >= 10 ? 1 : 2;
    if (a < 0.5 * 10 ** -d) return "0 ms · súbežne";
    return `${fmt(a, d)} ms ${v < 0 ? "zaostáva" : "predbieha"}`;
  }

  function renderStep() {
    const st = S.lastStep;
    $("stepEmpty").hidden = !!st;
    $("stepBody").hidden = !st;
    $("stepShow").hidden = !st;
    if (!st) return;
    const r = st.res;
    const head = $("stepHead");
    const hh = String(st.when.getHours()).padStart(2, "0"), mm = String(st.when.getMinutes()).padStart(2, "0"),
      ss = String(st.when.getSeconds()).padStart(2, "0");
    head.replaceChildren(document.createTextNode(`${fmt(st.v0, 0)} → ${fmt(st.v1, 0)} ot/min`), span("t", `${hh}:${mm}:${ss}`));
    const ms = (v, d = 1) => (Number.isFinite(v) ? fmt(v * 1000, d) + " ms" : "–");
    const rows = [
      ["Oneskorenie za žiadanou (50 %)", (m) => (Number.isFinite(m.lag) ? fmtSigned(m.lag * 1000, 1) + " ms" : "–")],
      ["Nábeh 10 – 90 %", (m) => ms(m.rise, 0)],
      ["Prekmit", (m) => (Number.isFinite(m.over) ? fmt(m.over, 1) + " %" : "–")],
      [`Ustálenie (± ${fmt(r.band, 0)} ot/min)`, (m) => (Number.isFinite(m.settle) ? ms(m.settle, 0) : "neustálené")],
    ];
    $("stepTable").replaceChildren(...rows.map(([name, f]) => {
      const tr = document.createElement("tr");
      const td0 = document.createElement("td");
      td0.textContent = name;
      const td1 = document.createElement("td");
      td1.textContent = f(r.m1);
      const td2 = document.createElement("td");
      td2.textContent = f(r.m2);
      tr.append(td0, td1, td2);
      return tr;
    }));
    $("sM2").textContent = leadText(-r.m2m1 * 1000);       // neskorsi prechod 50 % = motor 2 zaostava
    $("sM2pos").textContent = leadText(r.mmean);
    $("sEmax").textContent = Number.isFinite(r.emax) ? `${fmt(r.emax, 2)}°` + (Number.isFinite(r.mmax) ? ` (≈ ${fmtMs(r.mmax)})` : "") : "–";
    $("stepNote").textContent = `Časy od začiatku zmeny žiadanej (rampa ${Number.isFinite(r.rampS) ? fmt(r.rampS * 1000, 0) + " ms" : "–"}). ` +
      "Oneskorenie: + = motor prešiel 50 % zmeny neskôr než žiadaná. Rýchlosti vyhladené 10 ms centrovane, bez posunu.";
  }

  // ---------- historia zmien ----------
  const HIST_N = 10;
  function hms(d) {
    return [d.getHours(), d.getMinutes(), d.getSeconds()].map((x) => String(x).padStart(2, "0")).join(":");
  }
  function renderHistory() {
    const h = S.history;
    $("histEmpty").hidden = h.length > 0;
    $("histWrap").hidden = !h.length;
    $("histCsv").hidden = !h.length;
    const sec = (v) => (Number.isFinite(v) ? fmt(v, v < 10 ? 2 : 1) + " s" : "–");
    $("histBody").replaceChildren(...h.map((st) => {
      const r = st.res, tr = document.createElement("tr");
      tr.setAttribute("aria-selected", String(st === S.lastStep));
      tr.tabIndex = 0;
      const c0 = document.createElement("td");
      c0.append(document.createTextNode(`${fmt(st.v0, 0)} → ${fmt(st.v1, 0)}`), span("t", hms(st.when)));
      const lead = -r.m2m1 * 1000;
      const cells = [
        sec(r.rampS),
        Number.isFinite(r.m2.settle) ? sec(r.m2.settle) : "neustál.",
        Number.isFinite(lead) ? fmtSigned(lead, Math.abs(lead) >= 10 ? 0 : 1) + " ms" : "–",
        Number.isFinite(r.emax) ? fmt(r.emax, 1) + "°" : "–",
      ].map((t) => { const td = document.createElement("td"); td.textContent = t; return td; });
      if (Number.isFinite(r.emax) && S.status && r.emax > 0.5 * (S.status.rx.max_error_deg || 60)) cells[3].className = "bad";
      if (!Number.isFinite(r.m2.settle)) cells[1].className = "bad";
      tr.append(c0, ...cells);
      tr.title = `Motor 1: oneskorenie ${fmtSigned(r.m1.lag * 1000, 1)} ms, prekmit ${fmt(r.m1.over, 1)} %\n` +
        `Motor 2: oneskorenie ${fmtSigned(r.m2.lag * 1000, 1)} ms, prekmit ${fmt(r.m2.over, 1)} %`;
      const pick = () => { S.lastStep = st; renderStep(); renderHistory(); showStep(st); };
      tr.addEventListener("click", pick);
      tr.addEventListener("keydown", (ev) => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); pick(); } });
      return tr;
    }));
  }
  function exportHistory() {
    const cols = ["cas", "z_rpm", "na_rpm", "rampa_s", "m1_oneskorenie_ms", "m2_oneskorenie_ms", "m1_nabeh_ms", "m2_nabeh_ms",
      "m1_prekmit_pct", "m2_prekmit_pct", "m1_ustalenie_ms", "m2_ustalenie_ms", "m2_voci_m1_ms", "m2_voci_m1_poloha_ms",
      "max_odchylka_deg"];
    const n = (v, d) => (Number.isFinite(v) ? v.toFixed(d) : "");
    const lines = [cols.join(",")];
    for (const st of [...S.history].reverse()) {
      const r = st.res;
      lines.push([hms(st.when), n(st.v0, 0), n(st.v1, 0), n(r.rampS, 3), n(r.m1.lag * 1e3, 2), n(r.m2.lag * 1e3, 2),
        n(r.m1.rise * 1e3, 1), n(r.m2.rise * 1e3, 1), n(r.m1.over, 2), n(r.m2.over, 2), n(r.m1.settle * 1e3, 0),
        n(r.m2.settle * 1e3, 0), n(-r.m2m1 * 1e3, 2), n(r.mmean, 2), n(r.emax, 3)].join(","));
    }
    const blob = new Blob([lines.join("\n") + "\n"], { type: "text/csv" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `kd240_zmeny_${new Date().toISOString().replace(/[:T]/g, "-").slice(0, 19)}.csv`;
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 2000);
  }

  // ---------- rezimy osciloskopu ----------
  function setRunButtons() {
    for (const b of document.querySelectorAll("[data-run]")) {
      const on = (b.dataset.run === "live") === (S.mode === "live");
      b.setAttribute("aria-pressed", String(on));
    }
    renderInfo();
  }
  function renderInfo() {
    const info = $("scopeInfo");
    info.classList.toggle("armed", $("trigChk").checked);
    $("cursorClear").hidden = !S.cursors.length;
    if (S.cursors.length) {
      const ref = S.mode === "live" ? 0 : S.ref;
      const [a, b] = S.cursors;
      let t = "A " + relLabel(a - ref);
      if (b != null) t += " · B " + relLabel(b - ref) + " · Δt = " + fmtMs(Math.abs(b - a) * 1000);
      else t += " · klikni pre kurzor B";
      info.textContent = t;
    } else if ($("trigChk").checked) info.textContent = "Čakám na zmenu žiadanej rýchlosti…";
    else if (S.mode === "live") info.textContent = `Živý obraz · ${S.sweep ? "prekresľovanie" : "posúvanie"} · ${live ? fmt(live.hz / 1000, 0) : "2"} kHz`;
    else if (S.mode === "step") info.textContent = `Zmena ${fmt(S.shownStep.v0, 0)} → ${fmt(S.shownStep.v1, 0)} ot/min · klik: kurzor, koliesko: zoom`;
    else info.textContent = "Zastavené · klik: kurzor, koliesko: zoom, ťahanie: posun";
    info.title = S.mode === "live" ? "" : "Klik: kurzor A, druhý klik: kurzor B. Koliesko myši: zoom, ťahanie: posun, dvojklik: celé okno.";
  }
  function resetPanes() { for (const p of panes) p.disp = null; S.dirty = true; }
  function goLive() {
    S.mode = "live";
    S.src = live;
    S.view = S.full = null;
    S.shownStep = null;
    S.cursors = [];
    resetPanes();
    setRunButtons();
  }
  function goHold() {
    if (S.mode !== "live" || !live) return;
    const win = currentWindow(performance.now());
    if (!win) return;
    const i0 = lowerBound(live, live.lastT - KEEP_S), i1 = live.count;
    const td = win.sweep ? win.sweep.cur : win.t1;   // zastavene okno konci aktualnym casom
    S.src = live.slice(i0, i1);
    S.mode = "hold";
    S.ref = td;
    S.view = { t0: td - S.span, t1: td };
    S.full = { t0: S.src.T[0], t1: S.src.lastT };
    S.cursors = [];
    resetPanes();
    setRunButtons();
    renderStats();
  }
  function showStep(st) {
    if (!st) return;
    S.mode = "step";
    S.src = st.src;
    S.shownStep = st;
    S.ref = st.start;
    S.view = { t0: st.src.T[0], t1: st.src.lastT };
    S.full = { ...S.view };
    S.cursors = [];
    resetPanes();
    setRunButtons();
    renderStats();
  }

  // ---------- SSE ----------
  function onChunk(d) {
    if (!d || !d.n) return;
    if (!live || live.hz !== d.hz) { live = new Buf(d.hz); if (S.mode === "live") S.src = live; S.det.prev = NaN; S.det.start = null; }
    const dk = new Int32Array(b64bytes(d.dk));
    const cols = {};
    for (const c of COLS) cols[c] = new Float32Array(b64bytes(d.c[c]));
    const n = Math.min(d.n, dk.length);
    const epoch = live.epoch;
    const base = live.append(d.t0, dk, cols, n);
    if (live.epoch !== epoch) { S.det.prev = NaN; S.det.start = null; }   // server zacal novy cas
    detectSteps(live, base);
    S.lastArrival = performance.now();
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
    if (Number.isFinite(st.rx.g) && st.rx.g) S.g = st.rx.g;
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
    const ra = st.limits.ramp_rpm_s, rj = st.limits.ramp_jerk_rpm_s2;
    $("fRamp").textContent = `${fmt(ra, 0)} ot/min/s` + (rj > 0 ? " · S-krivka" : " · lineárna");
    const t400 = 400 / ra + (rj > 0 ? ra / rj : 0);
    $("rampNote").textContent = `0 → 400 za ${fmt(t400, 1)} s`;
    for (const b of document.querySelectorAll("#rampSeg button")) b.setAttribute("aria-pressed", String(+b.dataset.ramp === ra));
    if (running && st.tx.idle) $("fSet").textContent = `${fmt(st.tx.rpm_set, 0)} ot/min · stojí, 0 V`;
    $("fRxMode").textContent = st.rx.state !== "RUN" ? "–" : st.rx.catching ? "dobieha motor 1"
      : st.rx.holding ? "drží polohu (napätie zmrazené)" : "sleduje polohu";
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
    $("nRestarts").textContent = st.rx.restarts == null ? "–" : fmt(st.rx.restarts, 0);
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
    renderTuneValues();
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

  // ---------- doladenie regulatorov ----------
  function fmtGain(v) {
    if (!Number.isFinite(v)) return "";
    if (v === 0) return "0";
    return String(Number(v.toPrecision(4))).replace(".", ",");
  }
  function parseGain(s) {
    const t = String(s).trim().replace(",", ".");
    if (!t) return NaN;
    const v = Number(t);
    return Number.isFinite(v) ? v : NaN;
  }
  function boardTune(board) {
    const st = S.status;
    if (!st) return { gains: {}, limits: {}, msg: "", online: false };
    const b = board === 1 ? st.tx : st.rx;
    return { gains: b.gains || {}, limits: b.gain_limits || {}, msg: b.tune_msg || "",
      online: board === 1 ? true : st.rx.state !== "OFFLINE" };
  }
  function buildTuneGrid() {
    const def = GAINS[S.tuneBoard];
    $("tuneHelp").textContent = def.help;
    $("tuneFile").textContent = def.file;
    for (const b of document.querySelectorAll("[data-board]")) b.setAttribute("aria-selected", String(+b.dataset.board === S.tuneBoard));
    const grid = $("tuneGrid");
    grid.setAttribute("aria-labelledby", "tuneTab" + S.tuneBoard);
    const els = [];
    for (const r of def.rows) {
      const lbl = document.createElement("label");
      lbl.className = "lbl";
      lbl.htmlFor = "tune_" + r.k;
      lbl.title = r.title;
      lbl.append(document.createTextNode(r.lbl), span("unit", r.unit));
      const box = document.createElement("div");
      box.className = "inp";
      const inp = document.createElement("input");
      inp.id = "tune_" + r.k;
      inp.type = "text";
      inp.inputMode = "decimal";
      inp.autocomplete = "off";
      inp.spellcheck = false;
      inp.dataset.k = r.k;
      inp.title = r.title;
      const cur = span("cur", "");
      cur.id = "tunecur_" + r.k;
      box.append(inp, cur);
      const nudge = document.createElement("div");
      nudge.className = "nudge";
      for (const [txt, f, ttl] of [["−", 0.8, "−20 %"], ["+", 1.25, "+25 %"]]) {
        const b = document.createElement("button");
        b.type = "button";
        b.textContent = txt;
        b.title = ttl;
        b.setAttribute("aria-label", `${r.lbl} ${ttl}`);
        b.addEventListener("click", () => {
          const v = parseGain(inp.value);
          const base = Number.isFinite(v) ? v : boardTune(S.tuneBoard).gains[r.k];
          if (!Number.isFinite(base)) return;
          inp.value = fmtGain(base === 0 ? 0 : base * f);
          onTuneInput(inp);
        });
        nudge.append(b);
      }
      inp.addEventListener("input", () => onTuneInput(inp));
      inp.addEventListener("keydown", (ev) => { if (ev.key === "Enter") applyTune(); });
      els.push(lbl, box, nudge);
    }
    grid.replaceChildren(...els);
    renderTuneValues(true);
  }
  function onTuneInput(inp) {
    const k = inp.dataset.k;
    const { gains, limits } = boardTune(S.tuneBoard);
    const v = parseGain(inp.value);
    const lim = limits[k];
    const bad = !Number.isFinite(v) || (lim && (v < lim[0] || v > lim[1]));
    const changed = Number.isFinite(v) && Number.isFinite(gains[k]) && Math.abs(v - gains[k]) > 1e-12 * Math.max(1, Math.abs(v));
    inp.classList.toggle("invalid", bad);
    inp.classList.toggle("changed", !bad && changed);
    if (changed || bad) S.tuneDirty[S.tuneBoard][k] = inp.value;
    else delete S.tuneDirty[S.tuneBoard][k];
    updateTuneButtons();
  }
  function updateTuneButtons() {
    const dirty = S.tuneDirty[S.tuneBoard];
    const keys = Object.keys(dirty);
    const { online, gains } = boardTune(S.tuneBoard);
    const anyBad = !!document.querySelector("#tuneGrid input.invalid");
    const usable = online && Object.keys(gains).length > 0;
    $("tuneApply").disabled = !usable || !keys.length || anyBad;
    $("tuneApply").textContent = keys.length ? `Použiť zmeny (${keys.length})` : "Použiť zmeny";
    $("tuneReset").disabled = !usable;
  }
  function renderTuneValues(force) {
    const board = S.tuneBoard;
    const { gains, limits, msg, online } = boardTune(board);
    const def = GAINS[board];
    const usable = online && Object.keys(gains).length > 0;
    const dirty = S.tuneDirty[board];
    for (const r of def.rows) {
      const inp = $("tune_" + r.k);
      if (!inp) continue;
      inp.disabled = !usable;
      const g = gains[r.k];
      if (r.k in dirty) {                       // zmena sa uz prejavila v regulatore: uz nie je rozpracovana
        const v = parseGain(dirty[r.k]);
        if (Number.isFinite(v) && Number.isFinite(g) && Math.abs(v - g) <= 1e-6 * Math.max(Math.abs(v), 1e-9)) {
          delete dirty[r.k];
          if (document.activeElement !== inp) inp.classList.remove("changed", "invalid");
        }
      }
      const lim = limits[r.k];
      const cur = $("tunecur_" + r.k);
      cur.textContent = usable ? `aktuálne ${fmtGain(g)}` : "";
      inp.title = lim ? `${r.title} (rozsah ${fmtGain(lim[0])} až ${fmtGain(lim[1])})` : r.title;
      if ((force || !(r.k in S.tuneDirty[board])) && document.activeElement !== inp) {
        if (!(r.k in S.tuneDirty[board])) { inp.value = fmtGain(g); inp.classList.remove("changed", "invalid"); }
        else inp.value = S.tuneDirty[board][r.k];
      }
    }
    const m = $("tuneMsg");
    if (!online) m.replaceChildren(icon("serious"), span("", "Doska 2 neposiela telemetriu."));
    else if (!Object.keys(gains).length) m.replaceChildren(icon("neutral"), span("", board === 1 ? "Doladenie je len v režime voltage_pi." : "Doladenie je len v režime voltage_pd."));
    else if (msg) m.replaceChildren(icon(msg.includes("chyba") ? "warning" : "good"), span("", "Posledná zmena: " + msg));
    else m.replaceChildren();
    $("tuneToml").textContent = usable ? def.section + "\n" + def.rows.map((r) => `${r.k} = ${Number(gains[r.k].toPrecision(6))}`).join("\n") : "–";
    updateTuneButtons();
  }
  async function applyTune() {
    const board = S.tuneBoard;
    const dirty = S.tuneDirty[board];
    const set = {};
    for (const [k, s] of Object.entries(dirty)) {
      const v = parseGain(s);
      if (!Number.isFinite(v)) { toast("Neplatné číslo pri " + k); return; }
      set[k] = v;
    }
    if (!Object.keys(set).length) return;
    const r = await post("/api/tune", { board, set });
    if (r) toast("Doladenie: " + r.result);      // rozpracovane hodnoty zmiznu, ked ich potvrdi stav dosky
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
  for (const b of document.querySelectorAll("#rampSeg button")) {
    b.addEventListener("click", async () => {
      const r = await post("/api/ramp", { rpm_s: +b.dataset.ramp });
      if (r) toast(`Rozbeh ${b.dataset.ramp} ot/min/s`);
    });
  }
  $("histCsv").addEventListener("click", exportHistory);
  for (const b of document.querySelectorAll("[data-sview]")) {
    b.addEventListener("click", () => {
      S.speedView = b.dataset.sview;
      for (const x of document.querySelectorAll("[data-sview]")) x.setAttribute("aria-pressed", String(x === b));
      $("speedLegend").hidden = S.speedView === "diff";
      $("noteSpeed").textContent = S.speedView === "diff"
        ? "otáčky motora 2 mínus motora 1, + = motor 2 rýchlejší" : (S.smoothMs ? `vyhladené ${S.smoothMs} ms` : "surové vzorky 2 kHz");
      resetPanes();
    });
  }
  $("rxToggle").addEventListener("click", (ev) => post("/api/rx", { cmd: ev.currentTarget.dataset.cmd || "disable" }));
  $("rxReset").addEventListener("click", () => post("/api/rx", { cmd: "reset" }));

  for (const b of document.querySelectorAll("[data-board]")) {
    b.addEventListener("click", () => { S.tuneBoard = +b.dataset.board; buildTuneGrid(); });
  }
  $("tuneApply").addEventListener("click", applyTune);
  $("tuneReset").addEventListener("click", async () => {
    const board = S.tuneBoard;
    const r = await post("/api/tune", { board, defaults: true });
    if (r) { S.tuneDirty[board] = {}; toast("Doladenie: " + r.result); setTimeout(() => renderTuneValues(true), 700); }
  });

  for (const b of document.querySelectorAll("[data-run]")) {
    b.addEventListener("click", () => {
      $("trigChk").checked = false;
      if (b.dataset.run === "live") goLive(); else goHold();
    });
  }
  for (const b of document.querySelectorAll("[data-span]")) {
    b.addEventListener("click", () => {
      S.span = +b.dataset.span;
      for (const o of document.querySelectorAll("[data-span]")) o.setAttribute("aria-pressed", String(o === b));
      if (S.mode === "step" && S.view) S.view = { t0: S.ref - 0.2 * S.span, t1: S.ref + 0.8 * S.span };
      else if (S.mode === "hold" && S.view) S.view = { t0: S.view.t1 - S.span, t1: S.view.t1 };
      resetPanes();
      renderStats();
    });
  }
  for (const b of document.querySelectorAll("[data-sweep]")) {
    b.addEventListener("click", () => {
      S.sweep = b.dataset.sweep === "1";
      for (const o of document.querySelectorAll("[data-sweep]")) o.setAttribute("aria-pressed", String(o === b));
      resetPanes();
      renderInfo();
    });
  }
  $("smoothSel").addEventListener("change", (ev) => {
    S.smoothMs = +ev.target.value;
    $("noteSpeed").textContent = S.smoothMs ? `vyhladené ${S.smoothMs} ms` : "surové vzorky 2 kHz";
    S.dirty = true;
  });
  for (const b of document.querySelectorAll("[data-eunit]")) {
    b.addEventListener("click", () => {
      S.eunit = b.dataset.eunit;
      for (const o of document.querySelectorAll("[data-eunit]")) o.setAttribute("aria-pressed", String(o === b));
      const t = $("errTitle");
      t.replaceChildren(document.createTextNode(S.eunit === "ms" ? "Časový posun motora 2 voči motoru 1 " : "Odchýlka polohy motora 2 od motora 1 "),
        span("unit", S.eunit === "ms" ? "ms" : "°"));
      $("noteErr").textContent = S.eunit === "ms" ? "odchýlka / rýchlosť, nad 20 ot/min · − = zaostáva" : "vzorky v rovnakom čase PTP · − = motor 2 zaostáva";
      resetPanes();
    });
  }
  for (const b of document.querySelectorAll("[data-timing]")) {
    b.addEventListener("click", () => {
      S.timing = b.dataset.timing;
      for (const o of document.querySelectorAll("[data-timing]")) o.setAttribute("aria-pressed", String(o === b));
      $("noteTiming").textContent = S.timing === "lat" ? "od odoslania paketu na doske 1 po príjem na doske 2" : "rozdiel okamihov čítania polohy, doska 2 − doska 1";
      resetPanes();
    });
  }
  $("trigChk").addEventListener("change", () => {
    if ($("trigChk").checked && S.mode !== "live") goLive();
    renderInfo();
  });
  $("stepShow").addEventListener("click", () => showStep(S.lastStep));
  $("cursorClear").addEventListener("click", () => { S.cursors = []; S.dirty = true; renderInfo(); });
  $("csvBtn").addEventListener("click", exportCsv);
  for (const b of document.querySelectorAll(".legend button")) {
    b.addEventListener("click", () => {
      const c = b.dataset.series;
      S.enabled[c] = !S.enabled[c];
      b.setAttribute("aria-pressed", String(S.enabled[c]));
      resetPanes();
    });
  }

  // kurzor, kurzory A/B, zoom a posun nad grafmi
  const panesEl = $("panes");
  function localXY(ev) {
    const r = panes[0].canvas.getBoundingClientRect();
    const host = panesEl.getBoundingClientRect();
    S.hoverOffset = r.left - host.left;
    return { x: ev.clientX - r.left, y: ev.clientY - host.top };
  }
  function xToTime(x) {
    const win = currentWindow(performance.now());
    const pw = panes[0].w - M.L - M.R;
    if (!win || pw <= 0) return NaN;
    return win.t0 + ((x - M.L) / pw) * (win.t1 - win.t0);
  }
  panesEl.addEventListener("pointermove", (ev) => {
    const { x, y } = localXY(ev);
    if (S.drag && S.view) {
      if (Math.abs(x - S.drag.x) > 3) S.drag.moved = true;
      const pw = panes[0].w - M.L - M.R;
      const dt = ((x - S.drag.x) / pw) * (S.drag.view.t1 - S.drag.view.t0);
      if (S.drag.moved) S.view = { t0: S.drag.view.t0 - dt, t1: S.drag.view.t1 - dt };
    }
    S.hoverX = x; S.hoverY = y; S.dirty = true;
  });
  panesEl.addEventListener("pointerleave", () => { S.hoverX = null; S.drag = null; S.dirty = true; tooltip.hidden = true; });
  panesEl.addEventListener("pointerdown", (ev) => {
    if (S.mode === "live" || !S.view) return;
    S.drag = { x: localXY(ev).x, view: { ...S.view }, moved: false };
    panesEl.setPointerCapture(ev.pointerId);
  });
  panesEl.addEventListener("pointerup", (ev) => {
    if (!S.drag) return;
    const moved = S.drag.moved;
    S.drag = null;
    if (moved) { renderStats(); return; }
    const x = localXY(ev).x;
    if (x < M.L || x > panes[0].w - M.R) return;
    const t = xToTime(x);
    if (!Number.isFinite(t)) return;
    S.cursors = S.cursors.length === 1 ? [S.cursors[0], t] : [t];
    S.dirty = true;
    renderInfo();
  });
  panesEl.addEventListener("wheel", (ev) => {
    if (S.mode === "live" || !S.view) return;
    ev.preventDefault();
    const pw = panes[0].w - M.L - M.R;
    const { x } = localXY(ev);
    const f = Math.exp(ev.deltaY * 0.0015);
    const tc = S.view.t0 + ((x - M.L) / pw) * (S.view.t1 - S.view.t0);
    const t0 = tc - (tc - S.view.t0) * f, t1 = tc + (S.view.t1 - tc) * f;
    if (t1 - t0 < 0.004) return;
    S.view = { t0, t1 };
    resetPanes();
    clearTimeout(S.wheelTimer);
    S.wheelTimer = setTimeout(renderStats, 150);
  }, { passive: false });
  panesEl.addEventListener("dblclick", () => {
    if (S.mode === "live" || !S.full) return;
    S.view = { ...S.full };
    S.cursors = [];
    resetPanes();
    renderInfo();
    renderStats();
  });

  function exportCsv() {
    const win = currentWindow(performance.now());
    const src = S.mode === "live" ? live : S.src;
    if (!win || !src || !src.count) { toast("Nie sú dáta na export."); return; }
    const i0 = lowerBound(src, win.t0), i1 = lowerBound(src, win.t1);
    const names = ["t_ms", "rpm_ref", "speed1_rpm", "speed2_rpm", "sync_err_deg", "u1_v", "u2_v", "sample_skew_us", "lat_ms", "state2"];
    const lines = [names.join(",")];
    for (let i = i0; i < i1; i++) {
      const vals = [((src.T[i] - win.ref) * 1000).toFixed(2)];
      for (const c of COLS) { const v = src.C[c][i]; vals.push(Number.isFinite(v) ? String(+v.toFixed(5)) : ""); }
      lines.push(vals.join(","));
    }
    const blob = new Blob([lines.join("\n") + "\n"], { type: "text/csv" });
    const a = document.createElement("a");
    const stamp = new Date().toISOString().replace(/[:T]/g, "-").slice(0, 19);
    a.href = URL.createObjectURL(blob);
    a.download = `kd240_${S.mode === "step" ? "odozva" : "okno"}_2kHz_${stamp}.csv`;
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 2000);
    toast(`Uložených ${i1 - i0} riadkov (2 kHz)`);
  }

  // ---------- vykreslovanie ----------
  let lastFrame = performance.now();
  function frame(now) {
    const dt = Math.min(0.2, (now - lastFrame) / 1000);
    if (S.mode === "live" || S.dirty || S.hoverX != null) {
      lastFrame = now;
      const win = currentWindow(now);
      const src = S.mode === "live" ? live : S.src;
      const fd = win && src && src.count ? frameData(src, win.d0 ?? win.t0, win.d1 ?? win.t1) : null;
      panes.forEach((p, i) => drawPane(p, win, fd, i === panes.length - 1, dt));
      updateTooltip(win, fd);
      S.dirty = false;
      $("emptyState").hidden = !!(src && src.count);
    }
    requestAnimationFrame(frame);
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
  $("noteSpeed").textContent = "vyhladené 10 ms";
  $("noteErr").textContent = "vzorky v rovnakom čase PTP · − = motor 2 zaostáva";
  $("noteTiming").textContent = "od odoslania paketu na doske 1 po príjem na doske 2";
  resize();
  buildTuneGrid();
  renderStep();
  setRunButtons();
  connect();
  setInterval(() => { renderStats(); if (S.mode === "live") renderInfo(); }, 300);
  // poistka operatora: server vypne pohon, ak 15 s nepride ziadna poziadavka (napr. PC stratilo siet)
  setInterval(() => { fetch("/api/ping", { credentials: "same-origin", cache: "no-store" }).catch(() => {}); }, 2000);
  requestAnimationFrame(frame);
})();
