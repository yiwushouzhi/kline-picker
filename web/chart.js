/* 手机端自绘K线：日K/分钟/分时 + 均线 + 叠加指数，支持缩放、平移、逐日揭示。 */
(function () {
  const UP = "#e2575f";
  const DOWN = "#2fa88a";
  const GRID = "#232834";
  const TEXT = "#8b93a3";
  const MATCH = "#ff5a52";
  const LIGHT_GRID = "#dcdcdc";
  const LIGHT_TEXT = "#666666";
  const MIN_BARS = 20;
  const MAX_DAY_BARS = 400;
  const MAX_INTRA_BARS = 600;
  const MA_COLORS = ["#e6c07b", "#6cb6ff", "#c58fd6", "#59b8c4",
    "#e08a5f", "#8fbf6f"];

  function fmtPrice(v) {
    if (v == null || isNaN(v)) return "—";
    if (Math.abs(v) >= 1000) return v.toFixed(1);
    if (Math.abs(v) >= 100) return v.toFixed(2);
    return v.toFixed(3).replace(/0+$/, "").replace(/\.$/, "");
  }

  function fmtVol(v) {
    if (v == null || isNaN(v)) return "—";
    if (v >= 1e8) return (v / 1e8).toFixed(2) + "亿";
    if (v >= 1e4) return (v / 1e4).toFixed(1) + "万";
    return String(Math.round(v));
  }

  class KChart {
    constructor(canvas, opts) {
      this.canvas = canvas;
      this.ctx = canvas.getContext("2d");
      this.opts = Object.assign({
        up: UP, down: DOWN, maPeriods: [5, 10, 20, 30, 120, 250],
        maColors: MA_COLORS, maWidth: 1.2, light: false, chartBg: "",
      }, opts || {});
      this.mode = "day";
      this.data = null;
      this.left = 0;
      this.visible = 60;
      this.revealEnd = 0;
      this.matchIdx = 0;
      this.selected = -1;
      this.markers = [];
      this.levels = null;
      this.order = null;
      this._dragLevel = null;
      this._scale = null;
      this.pointers = new Map();
      this.dragX = 0;
      this.dragMoved = 0;
      this.pinchDist = 0;
      this.layout = null;
      this.w = 0;
      this.h = 0;
      this._szT = false;
      this._szAttempts = 0;
      this._bind();
      this.ro = new ResizeObserver(() => this.resize());
      this.ro.observe(canvas);
      if (canvas.parentElement && canvas.parentElement !== canvas) {
        this.ro.observe(canvas.parentElement);
      }
      window.addEventListener("resize", () => this._scheduleResize());
      if (window.visualViewport) {
        window.visualViewport.addEventListener("resize", () => this._scheduleResize());
      }
      this._scheduleResize();
    }

    // 手机（尤其微信内置浏览器）上弹层刚显示时 canvas 尺寸常为 0，
    // 这里持续重试直到拿到真实尺寸，避免空白。
    _scheduleResize() {
      if (this._szT) return;
      this._szT = true;
      const tryOnce = () => {
        this.resize();
        if (!this.w || !this.h) {
          this._szAttempts = (this._szAttempts || 0) + 1;
          if (this._szAttempts < 24) setTimeout(tryOnce, 50);
          else this._szT = false;
        } else {
          this._szAttempts = 0;
          this._szT = false;
        }
      };
      requestAnimationFrame(tryOnce);
    }

    setOptions(o) {
      Object.assign(this.opts, o || {});
      this.draw();
    }

    setData(d) {
      this.mode = "day";
      this.data = d;
      this.markers = d.markers || [];
      this.order = null;
      this.matchIdx = d.match_idx || 0;
      this.revealEnd = d.reveal_end == null ? d.dates.length - 1 : d.reveal_end;
      this.visible = Math.min(80, Math.max(MIN_BARS, this.revealEnd + 1));
      this.left = Math.max(0, this.revealEnd + 1 - this.visible);
      this.selected = -1;
      this._clamp();
      this.draw();
      this._emitBar();
    }

    setIntraday(d) {
      this.mode = d.mode || "min5";
      this.data = d;
      this.matchIdx = -1;
      const n = d.dates.length;
      this.revealEnd = n - 1;
      if (this.mode === "trend") {
        this.visible = Math.max(n, 2);
        this.left = 0;
      } else {
        this.visible = Math.min(140, Math.max(MIN_BARS, n));
        const anchor = d.anchor_idx == null ? n - 1 : d.anchor_idx;
        this.left = Math.max(0, anchor + 1 - this.visible);
      }
      this.selected = -1;
      this._clamp();
      this.draw();
      this._emitBar();
    }

    setMarkers(list) {
      this.markers = list || [];
      this.draw();
    }

    // 止盈止损线：{buy, take, stop, editable, onChange}
    setLevels(lv) {
      this.levels = lv || null;
      this._dragLevel = null;
      this.draw();
    }

    // 条件单触发线：{price, type}
    setOrder(order) {
      this.order = order && order.price != null ? order : null;
      this.draw();
    }

    _levelY(price) {
      const sc = this._scale;
      if (!sc || price == null) return null;
      return sc.padT + (sc.hi - price) / (sc.hi - sc.lo) * sc.priceH;
    }

    _levelHit(clientY) {
      if (!this.levels || !this._scale) return null;
      const y = clientY - this.canvas.getBoundingClientRect().top;
      const ty = this._levelY(this.levels.take);
      const sy = this._levelY(this.levels.stop);
      const dt = ty == null ? 1e9 : Math.abs(y - ty);
      const ds = sy == null ? 1e9 : Math.abs(y - sy);
      if (dt <= 28 && dt <= ds) return "take";
      if (ds <= 28) return "stop";
      return null;
    }

    _priceAt(clientY) {
      const sc = this._scale;
      if (!sc) return null;
      const rect = this.canvas.getBoundingClientRect();
      const y = Math.max(sc.padT, Math.min(sc.padT + sc.priceH, clientY - rect.top));
      return sc.hi - (y - sc.padT) / sc.priceH * (sc.hi - sc.lo);
    }

    _setLevelValue(which, price) {
      const lv = this.levels;
      if (!lv) return;
      const buy = +lv.buy || 0;
      if (which === "take") {
        lv.take = Math.max(buy > 0 ? buy * 1.005 : 0.01, price);
      } else {
        lv.stop = Math.min(buy > 0 ? buy * 0.995 : price, price);
        lv.stop = Math.max(0.01, lv.stop);
      }
      this.draw();
      if (lv.onChange) lv.onChange(lv);
    }

    nextDay() {
      if (!this.data || this.mode !== "day") return;
      const n = this.data.dates.length;
      if (this.revealEnd >= n - 1) return;
      const atEdge = this.left + this.visible >= this.revealEnd + 0.5;
      this.revealEnd += 1;
      this.selected = this.revealEnd;
      if (atEdge) this.left = Math.max(0, this.revealEnd + 1 - this.visible);
      this._clamp();
      this.draw();
      this._emitBar();
    }

    prevDay() {
      if (!this.data || this.mode !== "day") return;
      if (this.revealEnd <= this.matchIdx) return;
      this.revealEnd -= 1;
      this.selected = this.revealEnd;
      this._clamp();
      this.draw();
      this._emitBar();
    }

    // 把揭示位置设置到指定K线（自动成交后停在成交日）
    setReveal(idx) {
      if (!this.data || this.mode !== "day") return;
      const n = this.data.dates.length;
      this.revealEnd = Math.max(this.matchIdx, Math.min(n - 1, idx));
      this.selected = this.revealEnd;
      if (this.left > this.revealEnd) this.left = Math.max(0, this.revealEnd + 1 - this.visible);
      this._clamp();
      this.draw();
      this._emitBar();
    }

    reset() {
      if (!this.data) return;
      if (this.mode !== "day") {
        this.setIntraday(this.data);
        return;
      }
      this.revealEnd = Math.min(this.data.dates.length - 1,
        this.matchIdx + (this.data.reveal_after || 5));
      this.visible = Math.min(80, Math.max(MIN_BARS, this.revealEnd + 1));
      this.left = Math.max(0, this.revealEnd + 1 - this.visible);
      this.selected = -1;
      this._clamp();
      this.draw();
      this._emitBar();
    }

    fitAll() {
      if (!this.data) return;
      const n = this.data.dates.length;
      const cap = this.mode === "day" ? MAX_DAY_BARS : MAX_INTRA_BARS;
      const right = this.mode === "day" ? this.revealEnd + 1 : n;
      this.visible = Math.min(cap, Math.max(MIN_BARS, right));
      this.left = Math.max(0, right - this.visible);
      this.selected = -1;
      this._clamp();
      this.draw();
      this._emitBar();
    }

    state() {
      if (!this.data) return null;
      if (this.mode !== "day") {
        return {
          intraday: true,
          date: this.data.dates[this.data.dates.length - 1],
          mode: this.mode,
          count: this.data.dates.length,
          note: this.data.note || "",
        };
      }
      return {
        revealEnd: this.revealEnd,
        matchIdx: this.matchIdx,
        last: this.data.dates.length - 1,
        date: this.data.dates[this.revealEnd],
        matchDate: this.data.dates[this.matchIdx],
      };
    }

    resize() {
      const rect = this.canvas.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      this.w = rect.width;
      this.h = rect.height;
      const dpr = window.devicePixelRatio || 1;
      this.canvas.width = Math.round(rect.width * dpr);
      this.canvas.height = Math.round(rect.height * dpr);
      this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      this.draw();
    }

    // ---------------- 交互 ----------------
    _bind() {
      const c = this.canvas;
      c.addEventListener("pointerdown", (e) => {
        if (this.levels && this.levels.editable) {
          const which = this._levelHit(e.clientY);
          if (which) {
            this._dragLevel = which;
            try { c.setPointerCapture(e.pointerId); } catch (err) { /* 忽略 */ }
            return;
          }
        }
        c.setPointerCapture(e.pointerId);
        this.pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
        if (this.pointers.size === 1) {
          this.dragX = e.clientX;
          this.dragMoved = 0;
        } else if (this.pointers.size === 2) {
          const p = [...this.pointers.values()];
          this.pinchDist = Math.hypot(p[0].x - p[1].x, p[0].y - p[1].y);
        }
      });
      c.addEventListener("pointermove", (e) => {
        if (this._dragLevel) {
          const p = this._priceAt(e.clientY);
          if (p != null) this._setLevelValue(this._dragLevel, p);
          return;
        }
        if (!this.pointers.has(e.pointerId)) return;
        const prev = this.pointers.get(e.pointerId);
        this.pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
        if (this.pointers.size === 2) {
          const p = [...this.pointers.values()];
          const dist = Math.hypot(p[0].x - p[1].x, p[0].y - p[1].y);
          if (this.pinchDist > 0 && dist > 0) {
            const scale = this.pinchDist / dist;
            this._zoom(scale, (p[0].x + p[1].x) / 2 - c.getBoundingClientRect().left);
            this.pinchDist = dist;
          }
          return;
        }
        if (this.pointers.size === 1 && this.layout) {
          const dx = e.clientX - prev.x;
          this.dragMoved += Math.abs(dx);
          this.left -= dx / this.layout.step;
          this._clamp();
          this.draw();
        }
      });
      const end = (e) => {
        if (this._dragLevel) {
          this._dragLevel = null;
          if (this.levels && this.levels.onChange) this.levels.onChange(this.levels);
          return;
        }
        if (!this.pointers.has(e.pointerId)) return;
        const wasSingle = this.pointers.size === 1;
        this.pointers.delete(e.pointerId);
        if (this.pointers.size < 2) this.pinchDist = 0;
        if (wasSingle && this.dragMoved < 8) this._tap(e.clientX);
      };
      c.addEventListener("pointerup", end);
      c.addEventListener("pointercancel", (e) => {
        this._dragLevel = null;
        this.pointers.delete(e.pointerId);
        this.pinchDist = 0;
      });
      c.addEventListener("wheel", (e) => {
        if (!this.data) return;
        e.preventDefault();
        const rect = c.getBoundingClientRect();
        this._zoom(e.deltaY > 0 ? 1.12 : 0.89, e.clientX - rect.left);
      }, { passive: false });
    }

    _tap(clientX) {
      if (!this.data || !this.layout) return;
      const rect = this.canvas.getBoundingClientRect();
      const idx = this._indexAt(clientX - rect.left);
      if (idx == null) return;
      this.selected = idx === this.selected ? -1 : idx;
      this.draw();
      this._emitBar();
    }

    _zoom(scale, x) {
      if (!this.data) return;
      const cap = this.mode === "day" ? MAX_DAY_BARS : MAX_INTRA_BARS;
      const old = this.visible;
      this.visible = Math.min(cap, Math.max(MIN_BARS, old * scale));
      const change = this.visible - old;
      const ratio = this.layout
        ? Math.min(1, Math.max(0, (x - this.layout.padL) / this.layout.plotW)) : 1;
      this.left -= change * ratio;
      this._clamp();
      this.draw();
    }

    _clamp() {
      if (!this.data) return;
      const n = this.data.dates.length;
      const right = this.mode === "day" ? this.revealEnd + 1 : n;
      const maxLeft = Math.max(0, right - this.visible);
      if (this.left > maxLeft) this.left = maxLeft;
      if (this.left < 0) this.left = 0;
    }

    _indexAt(x) {
      const L = this.layout;
      if (!L || x < L.padL || x > L.padL + L.plotW) return null;
      const i = Math.round(this.left + (x - L.padL) / L.step - 0.5);
      const right = this.mode === "day" ? this.revealEnd : this.data.dates.length - 1;
      if (i < 0 || i > right) return null;
      return i;
    }

    _emitBar() {
      if (!this.opts.onBar) return;
      const n = this.data ? this.data.dates.length - 1 : -1;
      const idx = this.selected >= 0 ? this.selected
        : (this.mode === "day" ? this.revealEnd : n);
      this.opts.onBar(this.data || null, idx);
    }

    _colors() {
      return this.opts.light
        ? { grid: LIGHT_GRID, text: LIGHT_TEXT }
        : { grid: GRID, text: TEXT };
    }

    // ---------------- 绘制入口 ----------------
    draw() {
      const ctx = this.ctx;
      if (!this.w || !this.h) { this._scheduleResize(); return; }
      ctx.clearRect(0, 0, this.w, this.h);
      if (this.opts.chartBg) {
        ctx.fillStyle = this.opts.chartBg;
        ctx.fillRect(0, 0, this.w, this.h);
      }
      if (!this.data || !this.data.dates.length) {
        ctx.fillStyle = this._colors().text;
        ctx.font = "13px -apple-system, sans-serif";
        ctx.textAlign = "center";
        ctx.fillText("正在加载K线…", this.w / 2, this.h / 2);
        return;
      }
      if (this.mode === "trend") this._drawTrend();
      else this._drawCandles();
    }

    _layout(volRatio) {
      const padL = 8, padR = 54, padT = 12, padB = 18;
      const plotW = this.w - padL - padR;
      const volH = Math.max(30, (this.h - padT - padB) * (volRatio || 0.2));
      const gap = 8;
      const priceH = this.h - padT - padB - volH - gap;
      const step = plotW / this.visible;
      this.layout = { padL, padR, padT, padB, plotW, volH, gap, priceH, step,
        volY: padT + priceH + gap };
      return this.layout;
    }

    _drawCandles() {
      const ctx = this.ctx;
      const col = this._colors();
      const L = this._layout(0.2);
      const { padL, padR, padT, padB, plotW, volH, gap, priceH, step } = L;
      const d = this.data;
      const i0 = Math.max(0, Math.floor(this.left));
      const i1 = Math.min(this.revealEnd, Math.ceil(this.left + this.visible) - 1);

      let hi = -Infinity, lo = Infinity, vmax = 0;
      for (let i = i0; i <= i1; i++) {
        if (d.high[i] != null) hi = Math.max(hi, d.high[i]);
        if (d.low[i] != null) lo = Math.min(lo, d.low[i]);
        if (d.volume[i] != null) vmax = Math.max(vmax, d.volume[i]);
      }
      if (!isFinite(hi) || !isFinite(lo) || hi <= lo) {
        hi = (d.close[i1] || 0) * 1.02 + 1;
        lo = (d.close[i1] || 0) * 0.98 - 1;
      }
      // 有止盈止损线时把两条线纳入可视范围，避免默认价位跑到画布外
      if (this.levels) {
        if (this.levels.take != null) hi = Math.max(hi, this.levels.take);
        if (this.levels.stop != null) lo = Math.min(lo, this.levels.stop);
        // 历史回放的买入/卖出价位线同样要保证可见
        if (this.levels.buy != null) {
          hi = Math.max(hi, this.levels.buy); lo = Math.min(lo, this.levels.buy);
        }
        if (this.levels.sell != null) {
          hi = Math.max(hi, this.levels.sell); lo = Math.min(lo, this.levels.sell);
        }
      }
      // 挂着的条件单触发价也要在可视范围内
      if (this.order && this.order.price != null) {
        hi = Math.max(hi, this.order.price);
        lo = Math.min(lo, this.order.price);
      }
      const padY = (hi - lo) * 0.06;
      hi += padY;
      lo -= padY;
      this._scale = { hi, lo, padT, priceH };

      const x = (i) => padL + (i - this.left + 0.5) * step;
      const y = (p) => padT + (hi - p) / (hi - lo) * priceH;

      ctx.font = "10px -apple-system, sans-serif";
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      ctx.strokeStyle = col.grid;
      ctx.lineWidth = 1;
      for (let k = 0; k <= 4; k++) {
        const p = hi - (hi - lo) * k / 4;
        const py = y(p);
        ctx.beginPath();
        ctx.moveTo(padL, py + 0.5);
        ctx.lineTo(padL + plotW, py + 0.5);
        ctx.stroke();
        ctx.fillStyle = col.text;
        ctx.fillText(fmtPrice(p), padL + plotW + 6, py);
      }

      const labels = Math.min(4, Math.max(2, Math.floor(plotW / 90)));
      ctx.textAlign = "center";
      ctx.textBaseline = "top";
      for (let k = 0; k < labels; k++) {
        const i = Math.round(this.left + (this.visible - 1) * (k + 0.5) / labels);
        if (i < i0 || i > i1) continue;
        const px = x(i);
        ctx.strokeStyle = col.grid;
        ctx.beginPath();
        ctx.moveTo(px + 0.5, padT);
        ctx.lineTo(px + 0.5, this.h - padB);
        ctx.stroke();
        ctx.fillStyle = col.text;
        ctx.fillText(String(d.dates[i] || "").slice(5), px, this.h - padB + 4);
      }

      // 成交量
      const volY = padT + priceH + gap;
      const bw = Math.max(1, Math.min(9, step * 0.62));
      for (let i = i0; i <= i1; i++) {
        const v = d.volume[i];
        if (v == null || !vmax) continue;
        const h = Math.max(1, v / vmax * (volH - 2));
        ctx.globalAlpha = 0.55;
        ctx.fillStyle = d.close[i] >= d.open[i] ? this.opts.up : this.opts.down;
        ctx.fillRect(x(i) - bw / 2, volY + volH - h, bw, h);
        ctx.globalAlpha = 1;
      }
      ctx.strokeStyle = col.grid;
      ctx.beginPath();
      ctx.moveTo(padL, volY - 0.5);
      ctx.lineTo(padL + plotW, volY - 0.5);
      ctx.stroke();

      // K线
      for (let i = i0; i <= i1; i++) {
        const o = d.open[i], c = d.close[i], h = d.high[i], l = d.low[i];
        if (o == null || c == null || h == null || l == null) continue;
        const color = c >= o ? this.opts.up : this.opts.down;
        const cx = x(i);
        // 影线和实体共用同一个像素中心，避免影线偏到实体右侧
        const cc = Math.floor(cx) + 0.5;
        const bodyW = Math.max(1, Math.min(9, Math.round(step * 0.62)));
        ctx.strokeStyle = color;
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(cc, y(h));
        ctx.lineTo(cc, y(l));
        ctx.stroke();
        const top = y(Math.max(o, c));
        const bot = y(Math.min(o, c));
        ctx.fillStyle = color;
        ctx.fillRect(cc - bodyW / 2, top, bodyW, Math.max(1, bot - top));
      }

      // 叠加指数/板块：按可视区自身高低点缩放
      if (d.overlay && d.overlay.bars) {
        const vis = [];
        for (let i = i0; i <= i1; i++) {
          const b = d.overlay.bars[String(d.dates[i]).slice(0, 10)];
          if (b) vis.push([i, ...b]);
        }
        if (vis.length >= 2) {
          let olo = Infinity, ohi = -Infinity;
          for (const v of vis) {
            olo = Math.min(olo, v[3]);
            ohi = Math.max(ohi, v[2]);
          }
          const span = Math.max(ohi - olo, 1e-9);
          const top = padT + 6, bottom = padT + priceH - 6;
          const oy = (p) => bottom - (p - olo) / span * (bottom - top);
          const obw = Math.max(1, step * 0.36);
          for (const v of vis) {
            const [i, o, h, l, c] = v;
            const oc = c >= o ? "#ffb300" : "#42a5f5";
            const cx = x(i);
            ctx.globalAlpha = 0.75;
            ctx.strokeStyle = oc;
            ctx.lineWidth = 1;
            ctx.beginPath();
            ctx.moveTo(cx + step * 0.28, oy(h));
            ctx.lineTo(cx + step * 0.28, oy(l));
            ctx.stroke();
            const t = oy(Math.max(o, c)), b2 = oy(Math.min(o, c));
            ctx.fillStyle = oc;
            ctx.fillRect(cx + step * 0.28 - obw / 2, t,
              obw, Math.max(1, b2 - t));
            ctx.globalAlpha = 1;
          }
        }
      }

      // 均线
      const periods = d.mas && d.mas.length ? d.mas : this.opts.maPeriods;
      ctx.lineWidth = this.opts.maWidth || 1.2;
      periods.forEach((p, idx) => {
        const arr = d["ma" + p];
        if (!arr) return;
        ctx.strokeStyle = (this.opts.maColors && this.opts.maColors[idx])
          || MA_COLORS[idx % MA_COLORS.length];
        ctx.beginPath();
        let started = false;
        for (let i = i0; i <= i1; i++) {
          const v = arr[i];
          if (v == null) { started = false; continue; }
          const px = x(i), py = y(v);
          if (!started) { ctx.moveTo(px, py); started = true; }
          else ctx.lineTo(px, py);
        }
        ctx.stroke();
      });

      // 命中日标记
      if (this.matchIdx >= i0 && this.matchIdx <= i1) {
        const mx = x(this.matchIdx);
        ctx.save();
        ctx.setLineDash([3, 3]);
        ctx.strokeStyle = MATCH + "aa";
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(mx + 0.5, padT);
        ctx.lineTo(mx + 0.5, this.h - padB);
        ctx.stroke();
        ctx.restore();
        ctx.fillStyle = MATCH;
        ctx.beginPath();
        ctx.moveTo(mx, padT + 1);
        ctx.lineTo(mx - 4, padT + 8);
        ctx.lineTo(mx + 4, padT + 8);
        ctx.closePath();
        ctx.fill();
        const label = "命中";
        ctx.font = "10px -apple-system, sans-serif";
        const tw = ctx.measureText(label).width + 8;
        let lx = mx + 5;
        if (lx + tw > padL + plotW) lx = mx - tw - 5;
        ctx.fillStyle = "rgba(255,90,82,.18)";
        ctx.fillRect(lx, padT + 11, tw, 15);
        ctx.fillStyle = MATCH;
        ctx.textAlign = "left";
        ctx.textBaseline = "middle";
        ctx.fillText(label, lx + 4, padT + 19);
      }

      // 买卖标记：建仓/卖出K线三角标 + 价格虚线
      if (this.markers && this.markers.length) {
        for (const m of this.markers) {
          const i = m.idx;
          if (i == null || i < i0 || i > i1 || m.price == null) continue;
          const buy = m.type === "buy";
          const color = buy ? this.opts.up : this.opts.down;
          const mx = x(i);
          const mpy = Math.max(padT, Math.min(padT + priceH, y(m.price))) + 0.5;
          ctx.save();
          ctx.setLineDash([3, 3]);
          ctx.strokeStyle = color + "aa";
          ctx.lineWidth = 1;
          ctx.beginPath();
          ctx.moveTo(mx, mpy);
          ctx.lineTo(padL + plotW, mpy);
          ctx.stroke();
          ctx.restore();
          // 三角标：建仓在下方朝上，卖出在上方朝下（贴边时收进绘图区）
          const baseY = buy ? y(d.low[i]) : y(d.high[i]);
          const tipY = buy
            ? Math.min(padT + priceH - 22, baseY + 16)
            : Math.max(padT + 22, baseY - 16);
          ctx.fillStyle = color;
          ctx.beginPath();
          if (buy) {
            ctx.moveTo(mx, tipY);
            ctx.lineTo(mx - 6, tipY + 9);
            ctx.lineTo(mx + 6, tipY + 9);
          } else {
            ctx.moveTo(mx, tipY);
            ctx.lineTo(mx - 6, tipY - 9);
            ctx.lineTo(mx + 6, tipY - 9);
          }
          ctx.closePath();
          ctx.fill();
          ctx.font = "10px -apple-system, sans-serif";
          ctx.textAlign = "center";
          ctx.textBaseline = "middle";
          ctx.fillStyle = color;
          ctx.fillText(buy ? "买" : "卖", mx, buy ? tipY + 20 : tipY - 20);
        }
      }

      // 条件单触发线（虚线，右侧标签）
      if (this.order && this.order.price != null) {
        const py = y(this.order.price);
        if (py >= padT - 4 && py <= padT + priceH + 4) {
          const col2 = this.opts.light ? "#8a6a12" : "#e6c07b";
          ctx.save();
          ctx.setLineDash([6, 4]);
          ctx.strokeStyle = col2;
          ctx.lineWidth = 1.2;
          ctx.beginPath();
          ctx.moveTo(padL, py + 0.5);
          ctx.lineTo(padL + plotW, py + 0.5);
          ctx.stroke();
          ctx.restore();
          const label = `条件买 ${fmtPrice(this.order.price)}`;
          ctx.font = "10px -apple-system, sans-serif";
          const tw = ctx.measureText(label).width + 10;
          const bx = padL + plotW - tw - 4;
          ctx.globalAlpha = 0.9;
          ctx.fillStyle = col2;
          ctx.fillRect(bx, py - 8, tw, 16);
          ctx.globalAlpha = 1;
          ctx.fillStyle = "#1a1d23";
          ctx.textAlign = "center";
          ctx.textBaseline = "middle";
          ctx.fillText(label, bx + tw / 2, py);
        }
      }

      // 止盈/止损线：可拖动（编辑态加粗并显示手柄）
      if (this.levels) {
        const lv = this.levels;
        const drawLevel = (price, color, label) => {
          if (price == null) return;
          const py = y(price);
          if (py < padT - 4 || py > padT + priceH + 4) return;
          ctx.save();
          ctx.setLineDash([6, 4]);
          ctx.strokeStyle = color;
          ctx.lineWidth = lv.editable ? 1.6 : 1.2;
          ctx.beginPath();
          ctx.moveTo(padL, py + 0.5);
          ctx.lineTo(padL + plotW, py + 0.5);
          ctx.stroke();
          ctx.restore();
          ctx.font = "10px -apple-system, sans-serif";
          const tw = ctx.measureText(label).width + 10;
          const bx = padL + 4;
          ctx.globalAlpha = lv.editable ? 0.95 : 0.8;
          ctx.fillStyle = color;
          ctx.fillRect(bx, py - 8, tw, 16);
          ctx.globalAlpha = 1;
          ctx.fillStyle = "#fff";
          ctx.textAlign = "center";
          ctx.textBaseline = "middle";
          ctx.fillText(label, bx + tw / 2, py);
          if (lv.editable) {
            // 右侧拖动手柄
            ctx.beginPath();
            ctx.arc(padL + plotW - 6, py, 6, 0, Math.PI * 2);
            ctx.fillStyle = color;
            ctx.fill();
            ctx.strokeStyle = "#fff";
            ctx.lineWidth = 1.5;
            ctx.stroke();
          }
        };
        drawLevel(lv.take, this.opts.up, `止盈 ${fmtPrice(lv.take)}`);
        drawLevel(lv.stop, this.opts.down, `止损 ${fmtPrice(lv.stop)}`);
        // 历史回放：虚线标出该笔买入 / 卖出价位
        drawLevel(lv.sell, this.opts.light ? "#16707c" : "#4cc3ff",
          `卖出 ${fmtPrice(lv.sell)}`);
        drawLevel(lv.buy, this.opts.light ? "#b87700" : "#f0b429",
          `买入 ${fmtPrice(lv.buy)}`);
      }

      if (this.selected >= i0 && this.selected <= i1) {
        const sx = x(this.selected);
        ctx.save();
        ctx.setLineDash([2, 3]);
        ctx.strokeStyle = this.opts.light ? "#5a627066" : "#cfd6e466";
        ctx.beginPath();
        ctx.moveTo(sx + 0.5, padT);
        ctx.lineTo(sx + 0.5, this.h - padB);
        ctx.stroke();
        ctx.restore();
      }
    }

    _drawTrend() {
      const ctx = this.ctx;
      const col = this._colors();
      const L = this._layout(0.18);
      const { padL, padT, padB, plotW, volH, gap, priceH, step } = L;
      const d = this.data;
      const n = d.dates.length;
      const i0 = Math.max(0, Math.floor(this.left));
      const i1 = Math.min(n - 1, Math.ceil(this.left + this.visible) - 1);
      const prev = d.prev_close;
      let hi = -Infinity, lo = Infinity, vmax = 0;
      for (let i = i0; i <= i1; i++) {
        if (d.close[i] != null) { hi = Math.max(hi, d.close[i]); lo = Math.min(lo, d.close[i]); }
        if (d.avg && d.avg[i] != null) { hi = Math.max(hi, d.avg[i]); lo = Math.min(lo, d.avg[i]); }
        if (d.volume && d.volume[i] != null) vmax = Math.max(vmax, d.volume[i]);
      }
      if (prev != null) { hi = Math.max(hi, prev); lo = Math.min(lo, prev); }
      if (!isFinite(hi) || !isFinite(lo) || hi <= lo) {
        hi = (d.close[i1] || 0) * 1.01 + 1;
        lo = (d.close[i1] || 0) * 0.99 - 1;
      }
      const padY = (hi - lo) * 0.08;
      hi += padY; lo -= padY;
      const x = (i) => padL + (i - this.left + 0.5) * step;
      const y = (p) => padT + (hi - p) / (hi - lo) * priceH;

      ctx.font = "10px -apple-system, sans-serif";
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      ctx.strokeStyle = col.grid;
      ctx.lineWidth = 1;
      for (let k = 0; k <= 4; k++) {
        const p = hi - (hi - lo) * k / 4;
        const py = y(p);
        ctx.beginPath();
        ctx.moveTo(padL, py + 0.5);
        ctx.lineTo(padL + plotW, py + 0.5);
        ctx.stroke();
        ctx.fillStyle = col.text;
        ctx.fillText(fmtPrice(p), padL + plotW + 6, py);
      }

      const labels = Math.min(4, Math.max(2, Math.floor(plotW / 80)));
      ctx.textAlign = "center";
      ctx.textBaseline = "top";
      for (let k = 0; k < labels; k++) {
        const i = Math.round(this.left + (this.visible - 1) * (k + 0.5) / labels);
        if (i < i0 || i > i1) continue;
        const px = x(i);
        ctx.strokeStyle = col.grid;
        ctx.beginPath();
        ctx.moveTo(px + 0.5, padT);
        ctx.lineTo(px + 0.5, this.h - padB);
        ctx.stroke();
        ctx.fillStyle = col.text;
        const lab = String(d.dates[i] || "");
        ctx.fillText(lab.length >= 16 ? lab.slice(11, 16) : lab.slice(5), px,
          this.h - padB + 4);
      }

      const volY = padT + priceH + gap;
      const bw = Math.max(1, Math.min(9, step * 0.62));
      for (let i = i0; i <= i1; i++) {
        const v = d.volume ? d.volume[i] : null;
        if (v == null || !vmax) continue;
        const h = Math.max(1, v / vmax * (volH - 2));
        const c = d.close[i], o = i > 0 ? d.close[i - 1] : c;
        ctx.globalAlpha = 0.5;
        ctx.fillStyle = (c != null && o != null && c >= o)
          ? this.opts.up : this.opts.down;
        ctx.fillRect(x(i) - bw / 2, volY + volH - h, bw, h);
        ctx.globalAlpha = 1;
      }
      ctx.strokeStyle = col.grid;
      ctx.beginPath();
      ctx.moveTo(padL, volY - 0.5);
      ctx.lineTo(padL + plotW, volY - 0.5);
      ctx.stroke();

      if (prev != null) {
        ctx.save();
        ctx.setLineDash([4, 3]);
        ctx.strokeStyle = col.text + "99";
        ctx.beginPath();
        ctx.moveTo(padL, y(prev) + 0.5);
        ctx.lineTo(padL + plotW, y(prev) + 0.5);
        ctx.stroke();
        ctx.restore();
      }

      ctx.lineWidth = 1.3;
      ctx.strokeStyle = "#6cb6ff";
      ctx.beginPath();
      let started = false;
      for (let i = i0; i <= i1; i++) {
        const v = d.close[i];
        if (v == null) { started = false; continue; }
        const px = x(i), py = y(v);
        if (!started) { ctx.moveTo(px, py); started = true; }
        else ctx.lineTo(px, py);
      }
      ctx.stroke();

      if (d.avg) {
        ctx.lineWidth = 1.1;
        ctx.strokeStyle = "#e6c07b";
        ctx.beginPath();
        started = false;
        for (let i = i0; i <= i1; i++) {
          const v = d.avg[i];
          if (v == null) { started = false; continue; }
          const px = x(i), py = y(v);
          if (!started) { ctx.moveTo(px, py); started = true; }
          else ctx.lineTo(px, py);
        }
        ctx.stroke();
      }

      if (this.selected >= i0 && this.selected <= i1) {
        const sx = x(this.selected);
        ctx.save();
        ctx.setLineDash([2, 3]);
        ctx.strokeStyle = this.opts.light ? "#5a627066" : "#cfd6e466";
        ctx.beginPath();
        ctx.moveTo(sx + 0.5, padT);
        ctx.lineTo(sx + 0.5, this.h - padB);
        ctx.stroke();
        ctx.restore();
      }
    }
  }

  window.KChart = KChart;
  window.KChartUtil = { fmtPrice, fmtVol };
})();
