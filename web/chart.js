/* 手机端自绘日K：蜡烛 + 均线 + 成交量，支持双指缩放、单指平移、逐日揭示。 */
(function () {
  const UP = "#e2575f";
  const DOWN = "#2fa88a";
  const GRID = "#232834";
  const TEXT = "#8b93a3";
  const MATCH = "#ff5a52";
  const MA_COLORS = { 5: "#e6c07b", 10: "#6cb6ff", 20: "#c58fd6", 30: "#59b8c4" };
  const MIN_BARS = 20;
  const MAX_BARS = 160;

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
      this.opts = opts || {};
      this.data = null;
      this.left = 0;
      this.visible = 60;
      this.revealEnd = 0;
      this.matchIdx = 0;
      this.selected = -1;
      this.pointers = new Map();
      this.dragX = 0;
      this.dragMoved = 0;
      this.pinchDist = 0;
      this.layout = null;
      this.w = 0;
      this.h = 0;
      this._bind();
      this.ro = new ResizeObserver(() => this.resize());
      this.ro.observe(canvas.parentElement || canvas);
      this.resize();
    }

    setData(d) {
      this.data = d;
      this.matchIdx = d.match_idx || 0;
      this.revealEnd = d.reveal_end == null ? d.dates.length - 1 : d.reveal_end;
      this.visible = Math.min(80, Math.max(MIN_BARS, this.revealEnd + 1));
      this.left = Math.max(0, this.revealEnd + 1 - this.visible);
      this.selected = -1;
      this._clamp();
      this.draw();
      this._emitBar();
    }

    nextDay() {
      if (!this.data) return;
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
      if (!this.data) return;
      if (this.revealEnd <= this.matchIdx) return;
      this.revealEnd -= 1;
      this.selected = this.revealEnd;
      this._clamp();
      this.draw();
      this._emitBar();
    }

    reset() {
      if (!this.data) return;
      this.revealEnd = Math.min(this.data.dates.length - 1,
        this.matchIdx + (this.data.reveal_after || 5));
      this.visible = Math.min(80, Math.max(MIN_BARS, this.revealEnd + 1));
      this.left = Math.max(0, this.revealEnd + 1 - this.visible);
      this.selected = -1;
      this._clamp();
      this.draw();
      this._emitBar();
    }

    state() {
      if (!this.data) return null;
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
        if (!this.pointers.has(e.pointerId)) return;
        const wasSingle = this.pointers.size === 1;
        this.pointers.delete(e.pointerId);
        if (this.pointers.size < 2) this.pinchDist = 0;
        if (wasSingle && this.dragMoved < 8) this._tap(e.clientX);
      };
      c.addEventListener("pointerup", end);
      c.addEventListener("pointercancel", (e) => {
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
      const old = this.visible;
      this.visible = Math.min(MAX_BARS, Math.max(MIN_BARS, old * scale));
      const change = this.visible - old;
      const ratio = this.layout ? Math.min(1, Math.max(0, (x - this.layout.padL) / this.layout.plotW)) : 1;
      this.left -= change * ratio;
      this._clamp();
      this.draw();
    }

    _clamp() {
      if (!this.data) return;
      const maxLeft = Math.max(0, this.revealEnd + 1 - this.visible);
      if (this.left > maxLeft) this.left = maxLeft;
      if (this.left < 0) this.left = 0;
    }

    _indexAt(x) {
      const L = this.layout;
      if (!L || x < L.padL || x > L.padL + L.plotW) return null;
      const i = Math.round(this.left + (x - L.padL) / L.step - 0.5);
      if (i < 0 || i > this.revealEnd) return null;
      return i;
    }

    _emitBar() {
      if (!this.opts.onBar) return;
      const idx = this.selected >= 0 ? this.selected : this.revealEnd;
      this.opts.onBar(this.data ? this.data : null, idx);
    }

    // ---------------- 绘制 ----------------
    draw() {
      const ctx = this.ctx;
      if (!this.w || !this.h) return;
      ctx.clearRect(0, 0, this.w, this.h);
      if (!this.data || !this.data.dates.length) {
        ctx.fillStyle = TEXT;
        ctx.font = "13px -apple-system, sans-serif";
        ctx.textAlign = "center";
        ctx.fillText("正在加载K线…", this.w / 2, this.h / 2);
        return;
      }
      const padL = 8, padR = 54, padT = 12, padB = 18;
      const plotW = this.w - padL - padR;
      const volH = Math.max(34, (this.h - padT - padB) * 0.2);
      const gap = 8;
      const priceH = this.h - padT - padB - volH - gap;
      const step = plotW / this.visible;
      this.layout = { padL, padR, padT, padB, plotW, volH, gap, priceH, step,
        volY: padT + priceH + gap };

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
      const padY = (hi - lo) * 0.06;
      hi += padY;
      lo -= padY;

      const x = (i) => padL + (i - this.left + 0.5) * step;
      const y = (p) => padT + (hi - p) / (hi - lo) * priceH;

      // 网格与价格轴
      ctx.font = "10px -apple-system, sans-serif";
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      ctx.strokeStyle = GRID;
      ctx.lineWidth = 1;
      for (let k = 0; k <= 4; k++) {
        const p = hi - (hi - lo) * k / 4;
        const py = y(p);
        ctx.beginPath();
        ctx.moveTo(padL, py + 0.5);
        ctx.lineTo(padL + plotW, py + 0.5);
        ctx.stroke();
        ctx.fillStyle = TEXT;
        ctx.fillText(fmtPrice(p), padL + plotW + 6, py);
      }

      // 日期轴
      const labels = Math.min(4, Math.max(2, Math.floor(plotW / 90)));
      ctx.textAlign = "center";
      ctx.textBaseline = "top";
      for (let k = 0; k < labels; k++) {
        const i = Math.round(this.left + (this.visible - 1) * (k + 0.5) / labels);
        if (i < i0 || i > i1) continue;
        const px = x(i);
        ctx.strokeStyle = GRID;
        ctx.beginPath();
        ctx.moveTo(px + 0.5, padT);
        ctx.lineTo(px + 0.5, this.h - padB);
        ctx.stroke();
        ctx.fillStyle = TEXT;
        ctx.fillText(String(d.dates[i] || "").slice(5), px, this.h - padB + 4);
      }

      // 成交量
      const volY = padT + priceH + gap;
      const bw = Math.max(1, Math.min(9, step * 0.62));
      for (let i = i0; i <= i1; i++) {
        const v = d.volume[i];
        if (v == null || !vmax) continue;
        const h = Math.max(1, v / vmax * (volH - 2));
        ctx.fillStyle = (d.close[i] >= d.open[i] ? UP : DOWN) + "88";
        ctx.fillRect(x(i) - bw / 2, volY + volH - h, bw, h);
      }
      ctx.strokeStyle = GRID;
      ctx.beginPath();
      ctx.moveTo(padL, volY - 0.5);
      ctx.lineTo(padL + plotW, volY - 0.5);
      ctx.stroke();

      // K线
      for (let i = i0; i <= i1; i++) {
        const o = d.open[i], c = d.close[i], h = d.high[i], l = d.low[i];
        if (o == null || c == null || h == null || l == null) continue;
        const color = c >= o ? UP : DOWN;
        const cx = x(i);
        ctx.strokeStyle = color;
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(Math.round(cx) + 0.5, y(h));
        ctx.lineTo(Math.round(cx) + 0.5, y(l));
        ctx.stroke();
        const top = y(Math.max(o, c));
        const bot = y(Math.min(o, c));
        ctx.fillStyle = color;
        ctx.fillRect(cx - bw / 2, top, bw, Math.max(1, bot - top));
      }

      // 均线
      ctx.lineWidth = 1.2;
      for (const p of [5, 10, 20, 30]) {
        const arr = d["ma" + p];
        if (!arr) continue;
        ctx.strokeStyle = MA_COLORS[p];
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
      }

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

      // 选中十字线
      if (this.selected >= i0 && this.selected <= i1) {
        const sx = x(this.selected);
        ctx.save();
        ctx.setLineDash([2, 3]);
        ctx.strokeStyle = "#cfd6e466";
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
