"""电脑端五分钟 K 线训练：选股 → 开盘 → 买卖 → 结算。

手机版训练规则保持不变，本模块只服务电脑端「训练」菜单。

流程：
1. 选股：先选一个交易日，加载股票列表，点开个股看日K，满意的加入自选。
2. 开盘：从自选进入个股，点「开盘」后按 5 分钟 K 线推进，可暂停 / 继续 / 下一根。
3. 买入：主动买入（按当前收盘价成交）或挂单买入（价格上穿 / 下探成交）。
4. 卖出：T+1，买入次日起才能主动卖出或挂单卖出。
5. 资金：单一账户跨局结转，结算后写入账户总资金。

数据存 train_sessions.json：intraday 局记在 sessions 里（mode=intraday），
自选股存顶层 watchlist，账户总资金沿用 capital。
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta

import pandas as pd
from PySide6.QtCore import QDate, QSettings, Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox,
                               QDateEdit, QDialog, QDoubleSpinBox, QGridLayout,
                               QGroupBox, QHBoxLayout, QHeaderView,
                               QInputDialog, QLabel, QLineEdit, QMessageBox,
                               QPushButton, QSplitter, QStackedWidget,
                               QTableWidget, QTableWidgetItem, QVBoxLayout,
                               QWidget)

import data
from chart import KLineChart
from train_dialog import (DEFAULT_META, META_CAPS, META_KEYS,
                          TRAIN_BASE_DEFAULT, EquityCurve, MetaOptsDialog,
                          _flush_raw, _fmt_capital, _fmt_money, _fmt_pct,
                          _meta_options, _meta_req, _meta_user_opts, _new_id,
                          _read_raw, _save_meta_req, _save_meta_user_opts,
                          _write_raw)

INTRA_DAYS = 5          # 一局最多覆盖的交易日数（T+1 需要往后至少一天）
INTRA_DAYS_FALLBACK = 70   # 探测不到分钟数据时，日期选择器的兜底窗口（天）
INTRA_LIST_TOP = 300    # 随机股票池只数
INTRA_LIST_MAX = 800    # 列表最多展示只数（全部A股时截断）
WATCH_MAX = 200         # 自选股上限
SESSION_MAX = 500       # 训练记录上限
PAGE_PICK = 0
PAGE_TRADE = 1
SPEEDS = (("慢 2 秒", 2000), ("中 1.2 秒", 1200),
          ("快 0.6 秒", 600), ("极快 0.25 秒", 250))


# ===================== 会话计算 =====================

def _intraday_sessions(raw: dict) -> list:
    return [s for s in (raw.get("sessions") or [])
            if isinstance(s, dict) and s.get("mode") == "intraday"]


def _session_figures(sess: dict, last_price: float | None = None) -> dict:
    """按成交记录算现金 / 持股 / 市值 / 每笔盈亏。

    满仓进出：同一时间只有一笔持仓，卖出即为清仓。
    """
    base = float(sess.get("base") or TRAIN_BASE_DEFAULT)
    cash, shares = base, 0
    pos = None
    rounds = []
    trades = sorted(sess.get("trades") or [],
                    key=lambda t: (str(t.get("date") or ""), t.get("ts") or 0))
    for t in trades:
        try:
            price = float(t.get("price") or 0)
        except (TypeError, ValueError):
            continue
        qty = int(t.get("shares") or 0)
        if price <= 0 or qty <= 0:
            continue
        if t.get("action") == "buy":
            cash -= qty * price
            shares += qty
            pos = {"id": t.get("id"), "date": str(t.get("date") or "")[:16],
                   "day": str(t.get("date") or "")[:10], "price": price,
                   "shares": qty, "cost": qty * price,
                   "meta": t.get("meta") or {}}
        elif t.get("action") == "sell" and pos:
            cash += qty * price
            pnl = qty * (price - pos["price"])
            rounds.append({
                "id": pos["id"], "buy_date": pos["date"],
                "buy_price": pos["price"], "sell_date": str(t.get("date"))[:16],
                "sell_price": price, "shares": qty, "pnl": pnl,
                "ret": (pnl / pos["cost"] * 100) if pos["cost"] else 0.0,
            })
            shares = max(0, shares - qty)
            pos = None
    value = (shares * float(last_price)) if (shares and last_price) else 0.0
    equity = cash + value
    float_pnl = (shares * float(last_price) - pos["cost"]) if (pos and last_price) else 0.0
    return {"base": base, "cash": cash, "shares": shares, "equity": equity,
            "holding": shares > 0, "pos": pos, "rounds": rounds,
            "buy_day": pos["day"] if pos else "", "float_pnl": float_pnl}


def _account_curve(raw: dict) -> dict:
    """按每一笔平仓画账户资金曲线（跨局结转）。"""
    sessions = sorted(_intraday_sessions(raw),
                      key=lambda s: s.get("created") or 0)
    if not sessions:
        cap = float(raw.get("capital") or TRAIN_BASE_DEFAULT)
        return {"base": round(cap, 2), "values": [], "dates": []}
    cap = float(sessions[0].get("base") or TRAIN_BASE_DEFAULT)
    values = [round(cap, 2)]
    labels = ["起点"]
    for s in sessions:
        sb = float(s.get("base") or cap)
        if abs(sb - cap) > 0.01:
            cap = sb
            values.append(round(cap, 2))
            labels.append("本金")
        for r in _session_figures(s, None)["rounds"]:
            cap *= (1 + r["ret"] / 100.0)
            values.append(round(cap, 2))
            labels.append(r["sell_date"])
    return {"base": round(values[0], 2), "values": values, "dates": labels}


def _account_summary(raw: dict) -> dict:
    sessions = sorted(_intraday_sessions(raw),
                      key=lambda s: s.get("created") or 0)
    cap = float(raw.get("capital") or TRAIN_BASE_DEFAULT)
    init = float(raw.get("capital0") or 0)
    if init <= 0:
        init = float(sessions[0].get("base") or cap) if sessions else cap
    closed = 0
    wins = 0
    for s in sessions:
        for r in _session_figures(s, None)["rounds"]:
            closed += 1
            if r["pnl"] > 0:
                wins += 1
    return {"capital": cap, "initial": init, "profit": cap - init,
            "ret": ((cap / init - 1) * 100) if init else 0.0,
            "sessions": len(sessions), "closed": closed,
            "winrate": (wins / closed * 100) if closed else 0.0}


# ===================== 取数 =====================

def _pick_stocks(pool: dict) -> list:
    mode = pool.get("mode")
    if mode == "custom":
        codes = [c for c in (pool.get("codes") or [])]
        names = data.fetch_names(codes) if codes else {}
        return [{"code": c, "name": names.get(c, c)} for c in codes]
    if mode == "all":
        stocks = data.filter_universe(data.fetch_all_ashare(),
                                      pool.get("exclude") or {})
        return stocks[:INTRA_LIST_MAX]
    return data.fetch_stock_list(int(pool.get("n") or INTRA_LIST_TOP))


def _load_daily(code: str, date: str) -> pd.DataFrame:
    """选股预览：截至所选交易日的日K（不含之后的任何K线）。"""
    end_dt = datetime.strptime(date, "%Y-%m-%d")
    beg = (end_dt - timedelta(days=460)).strftime("%Y%m%d")
    df = data.fetch_kline(code, beg, end_dt.strftime("%Y%m%d"))
    if df is None or df.empty:
        raise RuntimeError("没有日K数据")
    df = df[df["date"].astype(str).str[:10] <= date].reset_index(drop=True)
    if len(df) < 25:
        raise RuntimeError("该日期前的日K不足 25 根")
    return df.tail(120)


def _load_bars(code: str, date: str) -> dict:
    """取所选交易日及之后若干交易日的 5 分钟K线。"""
    df = data.fetch_kline_min(code, 5)
    if df is None or df.empty:
        raise RuntimeError("没有5分钟数据：可用本机通达信分钟线，"
                           "否则仅支持最近约10周")
    df = df.copy()
    df["day"] = df["date"].astype(str).str[:10]
    days = sorted(df["day"].unique().tolist())
    if date not in days:
        raise RuntimeError(f"{date} 没有5分钟数据，可选范围 "
                           f"{days[0]} 至 {days[-1]}")
    idx = days.index(date)
    # 往前带一个交易日的分钟线做参照，开盘后从所选日第一根开始揭示
    use = days[max(0, idx - 1):idx + INTRA_DAYS]
    part = df[df["day"].isin(use)].reset_index(drop=True)
    start = int((part["day"] < date).sum())
    before = df[df["day"] < date]
    prev_close = (float(before["close"].iloc[-1]) if len(before)
                  else float(part["open"].iloc[0]))
    bars = [{"dt": str(r.get("date"))[:16], "day": str(r.get("date"))[:10],
             "o": float(r.get("open")), "h": float(r.get("high")),
             "l": float(r.get("low")), "c": float(r.get("close")),
             "v": float(r.get("volume") or 0)}
            for _, r in part.iterrows()]
    return {"code": code, "date": date, "days": use, "bars": bars,
            "prev_close": prev_close, "start": start}


# ===================== 线程 =====================

class _ListThread(QThread):
    ok = Signal(list)
    failed = Signal(str)

    def __init__(self, pool: dict, parent=None):
        super().__init__(parent)
        self._pool = pool

    def run(self):
        try:
            stocks = _pick_stocks(self._pool)
        except Exception as e:  # noqa: BLE001
            self.failed.emit(str(e))
            return
        self.ok.emit(stocks)


class _PreviewThread(QThread):
    ok = Signal(object)
    failed = Signal(str)

    def __init__(self, code: str, name: str, date: str, parent=None):
        super().__init__(parent)
        self._args = (code, name, date)

    def run(self):
        code, name, date = self._args
        try:
            df = _load_daily(code, date)
        except Exception as e:  # noqa: BLE001
            self.failed.emit(str(e))
            return
        self.ok.emit({"code": code, "name": name, "date": date, "df": df})


class _BarsThread(QThread):
    ok = Signal(object)
    failed = Signal(str)

    def __init__(self, code: str, date: str, parent=None):
        super().__init__(parent)
        self._args = (code, date)

    def run(self):
        code, date = self._args
        try:
            payload = _load_bars(code, date)
        except Exception as e:  # noqa: BLE001
            self.failed.emit(str(e))
            return
        self.ok.emit(payload)


class _ProbeThread(QThread):
    """探测分钟数据可用的日期窗口，用于限制日期选择器。"""
    ok = Signal(object)

    def run(self):
        try:
            df = data.fetch_kline_min("600000", 5)
        except Exception:  # noqa: BLE001
            self.ok.emit(None)
            return
        if df is None or df.empty:
            self.ok.emit(None)
            return
        days = sorted({str(x)[:10] for x in df["date"]})
        self.ok.emit((days[0], days[-1]) if days else None)


# ===================== 买入确认框 =====================

class BuyDialog(QDialog):
    """买入 / 挂单前确认：价格 + 建仓记录（按「建仓设置」的必填项显示）。"""

    def __init__(self, parent, title: str, price: float, editable: bool,
                 cash: float, opts: dict, req: dict, free_opts: dict,
                 hint: str = ""):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(430, 260)
        v = QVBoxLayout(self)
        if hint:
            lbl = QLabel(hint)
            lbl.setStyleSheet("color:#8b93a3;")
            lbl.setWordWrap(True)
            v.addWidget(lbl)

        g = QGridLayout()
        g.addWidget(QLabel("价格"), 0, 0)
        self.sp_price = QDoubleSpinBox()
        self.sp_price.setRange(0.01, 1e6)
        self.sp_price.setDecimals(2)
        self.sp_price.setSingleStep(0.01)
        self.sp_price.setValue(max(0.01, float(price)))
        self.sp_price.setReadOnly(not editable)
        self.sp_price.valueChanged.connect(self._update_qty)
        g.addWidget(self.sp_price, 0, 1)
        self.lbl_qty = QLabel("")
        self.lbl_qty.setStyleSheet("color:#8b93a3;")
        g.addWidget(self.lbl_qty, 0, 2)
        v.addLayout(g)
        self._cash = float(cash)
        self._update_qty()

        self.combos: dict = {}
        mg = QGridLayout()
        row = 0
        for key in META_KEYS:
            if not req.get(key, True):
                continue
            cb = QComboBox()
            if key in ("rr", "winrate"):
                vals = free_opts.get(key) or DEFAULT_META[key]
                cb.setEditable(True)
                cb.addItems([str(x) for x in vals[:8]])
                cb.setCurrentIndex(-1)
            else:
                vals = opts.get(key) or DEFAULT_META[key]
                cb.addItem("请选择", "")
                for x in vals:
                    cb.addItem(str(x), str(x))
            mg.addWidget(QLabel(META_CAPS[key] + "*"), row, 0)
            mg.addWidget(cb, row, 1)
            self.combos[key] = cb
            row += 1
        if self.combos:
            v.addLayout(mg)

        btns = QHBoxLayout()
        btns.addStretch(1)
        ok = QPushButton("确认")
        cancel = QPushButton("取消")
        btns.addWidget(ok)
        btns.addWidget(cancel)
        v.addLayout(btns)
        ok.clicked.connect(self._on_ok)
        cancel.clicked.connect(self.reject)

    def _update_qty(self):
        price = float(self.sp_price.value())
        qty = int(self._cash / price / 100) * 100 if price > 0 else 0
        self.lbl_qty.setText(f"可用 {_fmt_capital(self._cash)} · "
                             f"预计 {qty} 股")

    def _on_ok(self):
        for key, cb in self.combos.items():
            if key in ("rr", "winrate"):
                text = cb.currentText().strip()
                if not text:
                    QMessageBox.warning(self, "提示", f"请填写{META_CAPS[key]}")
                    return
                try:
                    val = float(text)
                except ValueError:
                    QMessageBox.warning(self, "提示", f"{META_CAPS[key]}要填数字")
                    return
                if key == "rr" and val <= 0:
                    QMessageBox.warning(self, "提示", "盈亏比要大于 0")
                    return
                if key == "winrate" and not (0 <= val <= 100):
                    QMessageBox.warning(self, "提示", "胜率填 0-100")
                    return
                continue
            if not str(cb.currentData() or "").strip():
                QMessageBox.warning(self, "提示", f"请选择{META_CAPS[key]}")
                return
        self.accept()

    def price(self) -> float:
        return round(float(self.sp_price.value()), 2)

    def meta(self) -> dict | None:
        out: dict = {}
        for key, cb in self.combos.items():
            if key in ("rr", "winrate"):
                text = cb.currentText().strip()
                if not text:
                    continue
                try:
                    val = float(text)
                except ValueError:
                    continue
                if key == "winrate" and not (0 <= val <= 100):
                    continue
                if key == "rr" and val <= 0:
                    continue
                out[key] = round(val, 2)
            else:
                val = str(cb.currentData() or "").strip()
                if val:
                    out[key] = val
        return out or None


# ===================== 训练窗口 =====================

class IntradayTrainDialog(QDialog):
    def __init__(self, parent=None, settings: QSettings | None = None):
        super().__init__(parent)
        self.setWindowTitle("五分钟训练")
        self.setMinimumSize(1000, 640)
        self.settings = settings or QSettings("StockPicker", "StockPicker")

        self.stocks: list = []
        self.watch: list = [dict(x) for x in (_read_raw().get("watchlist") or [])
                            if isinstance(x, dict) and x.get("code")][:WATCH_MAX]
        self.stock: dict | None = None      # 当前个股 {code,name,date}
        self.bars: list = []
        self.df_min = None
        self.days: list = []
        self.prev_close = 0.0
        self.reveal = 0
        self.session: dict | None = None
        self._resume_sid = ""
        self._preview_code = ""
        self._threads: list = []

        self._build_ui()
        self._style_chart()
        self._refresh_watch()
        self._refresh_account()
        self._update_actions()
        self._restore_geometry()
        self._start_probe()
        QTimer.singleShot(0, self._maybe_resume)
        QTimer.singleShot(150, self._load_stocks)
        self._status("先选一个交易日，加载股票列表，再看图挑进自选。")

    def _spawn(self, th):
        """后台线程统一登记，跑完再释放，避免被回收导致崩溃。"""
        self._threads.append(th)
        th.finished.connect(lambda t=th: self._drop_thread(t))
        th.finished.connect(th.deleteLater)
        th.start()

    def _drop_thread(self, th):
        if th in self._threads:
            self._threads.remove(th)

    # ---------------- 界面 ----------------
    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 6)
        root.setSpacing(6)

        self.stack = QStackedWidget()
        self.stack.addWidget(self._build_pick_page())
        self.stack.addWidget(self._build_trade_page())
        root.addWidget(self.stack, 1)

        self.lbl_status = QLabel("")
        self.lbl_status.setWordWrap(True)
        root.addWidget(self.lbl_status)

    def _build_pick_page(self) -> QWidget:
        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(6)

        top = QHBoxLayout()
        top.addWidget(QLabel("选股日期"))
        self.de_date = QDateEdit(QDate.currentDate())
        self.de_date.setCalendarPopup(True)
        self.de_date.setDisplayFormat("yyyy-MM-dd")
        self.de_date.setMinimumDate(QDate.currentDate()
                                    .addDays(-INTRA_DAYS_FALLBACK - 30))
        top.addWidget(self.de_date)
        top.addSpacing(10)
        top.addWidget(QLabel("股票池"))
        self.cb_pool = QComboBox()
        self.cb_pool.addItem("随机 300 只", "random")
        self.cb_pool.addItem("全部 A 股", "all")
        self.cb_pool.addItem("自定义代码", "custom")
        self.cb_pool.currentIndexChanged.connect(self._sync_pool)
        top.addWidget(self.cb_pool)
        self.ed_codes = QLineEdit()
        self.ed_codes.setPlaceholderText("如 600000,000001（逗号分隔）")
        self.ed_codes.setEnabled(False)
        top.addWidget(self.ed_codes, 2)
        self.chk_st = QCheckBox("排除ST")
        self.chk_kc = QCheckBox("排除科创")
        self.chk_cy = QCheckBox("排除创业")
        self.chk_bj = QCheckBox("排除北交")
        for w in (self.chk_st, self.chk_kc, self.chk_cy, self.chk_bj):
            w.setChecked(True)
            w.setEnabled(False)
            top.addWidget(w)
        self.btn_list = QPushButton("加载股票列表")
        self.btn_list.clicked.connect(self._load_stocks)
        top.addWidget(self.btn_list)
        top.addSpacing(10)
        self.btn_meta_opts = QPushButton("建仓设置")
        self.btn_meta_opts.clicked.connect(self._open_meta_opts)
        top.addWidget(self.btn_meta_opts)
        self.btn_reset = QPushButton("重置资金")
        self.btn_reset.clicked.connect(self._reset_capital)
        top.addWidget(self.btn_reset)
        v.addLayout(top)

        self.lbl_range = QLabel("5分钟数据可用范围探测中…")
        self.lbl_range.setStyleSheet("color:#8b93a3;")
        v.addWidget(self.lbl_range)

        split = QSplitter(Qt.Vertical)
        top_split = QSplitter(Qt.Horizontal)

        left = QGroupBox("股票列表")
        lv = QVBoxLayout(left)
        self.ed_filter = QLineEdit()
        self.ed_filter.setPlaceholderText("输入代码或名称过滤")
        self.ed_filter.textChanged.connect(self._filter_stocks)
        lv.addWidget(self.ed_filter)
        self.tbl_stocks = self._make_table(["代码", "名称"])
        self.tbl_stocks.cellClicked.connect(self._on_stock_clicked)
        self.tbl_stocks.cellDoubleClicked.connect(
            lambda r, _c: self._add_watch(r))
        lv.addWidget(self.tbl_stocks, 1)
        top_split.addWidget(left)

        right = QGroupBox("个股图形（截至所选日期）")
        rv = QVBoxLayout(right)
        self.chart_preview = KLineChart()
        self.chart_preview.setMinimumSize(360, 200)
        rv.addWidget(self.chart_preview, 1)
        top_split.addWidget(right)
        top_split.setSizes([340, 760])
        split.addWidget(top_split)

        bottom = QWidget()
        bh = QHBoxLayout(bottom)
        bh.setContentsMargins(0, 0, 0, 0)
        bh.setSpacing(8)

        grp_watch = QGroupBox("自选股（训练专用）")
        wv = QVBoxLayout(grp_watch)
        self.tbl_watch = self._make_table(["代码", "名称", "日期"])
        self.tbl_watch.cellDoubleClicked.connect(
            lambda r, _c: self._enter_watch(r))
        wv.addWidget(self.tbl_watch, 1)
        wb = QHBoxLayout()
        self.btn_add_watch = QPushButton("加入自选")
        self.btn_add_watch.clicked.connect(
            lambda: self._add_watch(self.tbl_stocks.currentRow()))
        self.btn_del_watch = QPushButton("移除")
        self.btn_del_watch.clicked.connect(self._remove_watch)
        self.btn_enter_watch = QPushButton("进入个股")
        self.btn_enter_watch.clicked.connect(
            lambda: self._enter_watch(self.tbl_watch.currentRow()))
        wb.addWidget(self.btn_add_watch)
        wb.addWidget(self.btn_del_watch)
        wb.addStretch(1)
        wb.addWidget(self.btn_enter_watch)
        wv.addLayout(wb)
        bh.addWidget(grp_watch, 1)

        grp_acc = QGroupBox("账户资金（跨局结转）")
        av = QVBoxLayout(grp_acc)
        ag = QGridLayout()
        ag.setHorizontalSpacing(10)
        self.lbl_acc_capital = self._acc_cell(ag, 0, 0, "账户总资金")
        self.lbl_acc_profit = self._acc_cell(ag, 0, 1, "累计盈亏")
        self.lbl_acc_ret = self._acc_cell(ag, 0, 2, "累计收益率")
        self.lbl_acc_win = self._acc_cell(ag, 1, 0, "平仓胜率")
        self.lbl_acc_closed = self._acc_cell(ag, 1, 1, "已平笔数")
        self.lbl_acc_sessions = self._acc_cell(ag, 1, 2, "训练局数")
        av.addLayout(ag)
        self.curve = EquityCurve()
        av.addWidget(self.curve)
        self.tbl_acc = self._make_table(
            ["局号", "日期", "股票", "收益率", "状态"])
        av.addWidget(self.tbl_acc, 1)
        bh.addWidget(grp_acc, 1)
        split.addWidget(bottom)
        split.setSizes([430, 210])
        v.addWidget(split, 1)
        return page

    def _build_trade_page(self) -> QWidget:
        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(4)

        bar = QHBoxLayout()
        self.btn_back = QPushButton("返回选股")
        self.btn_back.clicked.connect(self._back_to_pick)
        bar.addWidget(self.btn_back)
        self.lbl_title = QLabel("")
        f = self.lbl_title.font()
        f.setBold(True)
        self.lbl_title.setFont(f)
        bar.addWidget(self.lbl_title)
        bar.addSpacing(12)
        self.btn_open = QPushButton("开盘")
        self.btn_open.clicked.connect(self._on_open)
        self.btn_play = QPushButton("暂停")
        self.btn_play.clicked.connect(self._toggle_play)
        self.btn_next = QPushButton("下一根")
        self.btn_next.clicked.connect(self._advance)
        bar.addWidget(self.btn_open)
        bar.addWidget(self.btn_play)
        bar.addWidget(self.btn_next)
        bar.addWidget(QLabel("速度"))
        self.cb_speed = QComboBox()
        for label, ms in SPEEDS:
            self.cb_speed.addItem(label, ms)
        self.cb_speed.setCurrentIndex(1)
        self.cb_speed.currentIndexChanged.connect(self._on_speed)
        bar.addWidget(self.cb_speed)
        bar.addStretch(1)
        self.btn_end = QPushButton("结束本局")
        self.btn_end.clicked.connect(self._end_session)
        bar.addWidget(self.btn_end)
        v.addLayout(bar)

        bar2 = QHBoxLayout()
        self.btn_buy = QPushButton("主动买入")
        self.btn_buy.clicked.connect(lambda: self._begin_buy("now"))
        self.btn_order_buy = QPushButton("挂单买入")
        self.btn_order_buy.clicked.connect(lambda: self._begin_buy("order"))
        self.btn_sell = QPushButton("主动卖出")
        self.btn_sell.clicked.connect(lambda: self._begin_sell("now"))
        self.btn_order_sell = QPushButton("挂单卖出")
        self.btn_order_sell.clicked.connect(lambda: self._begin_sell("order"))
        self.btn_drop_order = QPushButton("撤单")
        self.btn_drop_order.clicked.connect(self._drop_order)
        for w in (self.btn_buy, self.btn_order_buy, self.btn_sell,
                  self.btn_order_sell, self.btn_drop_order):
            w.setMinimumWidth(84)
            bar2.addWidget(w)
        bar2.addSpacing(12)
        self.lbl_order = QLabel("")
        self.lbl_order.setStyleSheet("color:#a86fd6;")
        bar2.addWidget(self.lbl_order, 1)
        v.addLayout(bar2)

        self.lbl_hud = QLabel("")
        self.lbl_hud.setWordWrap(True)
        v.addWidget(self.lbl_hud)

        self.chart = KLineChart()
        self.chart.setMinimumSize(420, 240)
        v.addWidget(self.chart, 1)

        self.timer = QTimer(self)
        self.timer.setInterval(SPEEDS[1][1])
        self.timer.timeout.connect(self._advance)
        return page

    def _make_table(self, headers: list) -> QTableWidget:
        t = QTableWidget(0, len(headers))
        t.setHorizontalHeaderLabels(headers)
        t.verticalHeader().setVisible(False)
        t.setEditTriggers(QAbstractItemView.NoEditTriggers)
        t.setSelectionBehavior(QAbstractItemView.SelectRows)
        t.setSelectionMode(QAbstractItemView.SingleSelection)
        hh = t.horizontalHeader()
        for c in range(len(headers) - 1):
            hh.setSectionResizeMode(c, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(len(headers) - 1, QHeaderView.Stretch)
        return t

    def _acc_cell(self, grid: QGridLayout, row: int, col: int,
                  caption: str) -> QLabel:
        box = QVBoxLayout()
        box.setSpacing(0)
        val = QLabel("—")
        val.setAlignment(Qt.AlignCenter)
        f = val.font()
        f.setBold(True)
        val.setFont(f)
        cap = QLabel(caption)
        cap.setAlignment(Qt.AlignCenter)
        cap.setStyleSheet("color:#8b93a3;")
        w = QWidget()
        w.setLayout(box)
        box.addWidget(val)
        box.addWidget(cap)
        grid.addWidget(w, row, col)
        return val

    def _style_chart(self):
        bg = str(self.settings.value("chart_bg", "#0f1115"))
        up = self.settings.value("chart_up")
        down = self.settings.value("chart_down")
        for chart in (self.chart_preview, self.chart):
            chart.set_bg(bg)
            if up and down:
                chart.set_updown_colors(str(up), str(down))
        self.curve.set_bg(bg)

    def _restore_geometry(self):
        geo = self.settings.value("train_intraday_geo")
        if geo is not None:
            self.restoreGeometry(geo)

    def _sync_pool(self):
        mode = self.cb_pool.currentData()
        self.ed_codes.setEnabled(mode == "custom")
        for w in (self.chk_st, self.chk_kc, self.chk_cy, self.chk_bj):
            w.setEnabled(mode == "all")

    def _status(self, text: str):
        self.lbl_status.setText(text)

    # ---------------- 数据可用范围 ----------------
    def _start_probe(self):
        th = _ProbeThread(self)
        th.ok.connect(self._on_probe)
        self._spawn(th)

    def _on_probe(self, span):
        if not span:
            self.lbl_range.setText(
                "无法确认5分钟数据的可用范围：没配本机通达信时仅支持最近约10周，"
                "选好日期后点「进入个股」会再校验。")
            return
        lo, hi = span
        qlo = QDate.fromString(lo, "yyyy-MM-dd")
        qhi = QDate.fromString(hi, "yyyy-MM-dd")
        if not (qlo.isValid() and qhi.isValid()):
            return
        self.de_date.setMinimumDate(qlo)
        self.de_date.setMaximumDate(qhi)
        self.de_date.setDate(qhi)
        self.lbl_range.setText(f"5分钟数据可用：{lo} 至 {hi}"
                               "（超出范围请先在本机通达信下载分钟数据）")

    # ---------------- 股票列表 / 预览 ----------------
    def _load_stocks(self):
        mode = self.cb_pool.currentData()
        if mode == "custom":
            codes = [c.strip() for c in self.ed_codes.text().split(",")]
            codes = [c for c in codes if c.isdigit() and len(c) == 6]
            if not codes:
                self._status("请填写自定义股票代码（6 位数字，逗号分隔）")
                return
            pool = {"mode": "custom", "codes": codes}
        elif mode == "all":
            pool = {"mode": "all",
                    "exclude": {"st": self.chk_st.isChecked(),
                                "star": self.chk_kc.isChecked(),
                                "chinext": self.chk_cy.isChecked(),
                                "bse": self.chk_bj.isChecked()}}
        else:
            pool = {"mode": "random", "n": INTRA_LIST_TOP}
        self.btn_list.setEnabled(False)
        self._status("正在加载股票列表…")
        th = _ListThread(pool, self)
        th.ok.connect(self._on_stocks)
        th.failed.connect(self._on_stocks_failed)
        th.finished.connect(lambda: self.btn_list.setEnabled(True))
        self._spawn(th)

    def _on_stocks(self, stocks: list):
        self.stocks = [s for s in (stocks or []) if s.get("code")]
        self.tbl_stocks.setRowCount(0)
        for s in self.stocks:
            row = self.tbl_stocks.rowCount()
            self.tbl_stocks.insertRow(row)
            item = QTableWidgetItem(str(s["code"]))
            self.tbl_stocks.setItem(row, 0, item)
            self.tbl_stocks.setItem(row, 1, QTableWidgetItem(str(s.get("name") or "")))
        note = f"已加载 {len(self.stocks)} 只，点一行看图形，双击加入自选。"
        if self.cb_pool.currentData() == "all" and len(self.stocks) >= INTRA_LIST_MAX:
            note += f"（全部A股只展示前 {INTRA_LIST_MAX} 只）"
        self._status(note)
        self._filter_stocks(self.ed_filter.text())

    def _on_stocks_failed(self, msg: str):
        self._status(f"加载股票列表失败：{msg}")

    def _filter_stocks(self, text: str):
        key = text.strip().upper()
        for row in range(self.tbl_stocks.rowCount()):
            if not key:
                self.tbl_stocks.setRowHidden(row, False)
                continue
            code = self.tbl_stocks.item(row, 0)
            name = self.tbl_stocks.item(row, 1)
            hit = ((code and key in code.text().upper())
                   or (name and key in name.text().upper()))
            self.tbl_stocks.setRowHidden(row, not hit)

    def _on_stock_clicked(self, row: int, _col: int):
        item = self.tbl_stocks.item(row, 0)
        if item is None:
            return
        name_item = self.tbl_stocks.item(row, 1)
        code = item.text().strip()
        name = name_item.text() if name_item else code
        self._preview(code, name)

    def _preview(self, code: str, name: str):
        date = self.de_date.date().toString("yyyy-MM-dd")
        self._preview_code = code
        self.chart_preview.set_loading(f"正在加载 {code} {date} 的日K…")
        th = _PreviewThread(code, name, date, self)
        th.ok.connect(self._on_preview)
        th.failed.connect(self._on_preview_failed)
        self._spawn(th)

    def _on_preview(self, payload: dict):
        if payload.get("code") != self._preview_code:
            return
        self.chart_preview.set_data(payload["code"], payload["name"],
                                    payload["df"], payload["date"])
        self.chart_preview.fit_all()
        self._status(f"{payload['name']} {payload['code']} 截至 "
                     f"{payload['date']} 的日K，满意就加入自选。")

    def _on_preview_failed(self, msg: str):
        self.chart_preview.set_loading(f"加载失败：{msg}")
        self._status(f"预览失败：{msg}")

    # ---------------- 自选股 ----------------
    def _refresh_watch(self):
        self.tbl_watch.setRowCount(0)
        for s in self.watch:
            row = self.tbl_watch.rowCount()
            self.tbl_watch.insertRow(row)
            self.tbl_watch.setItem(row, 0, QTableWidgetItem(str(s.get("code"))))
            self.tbl_watch.setItem(row, 1, QTableWidgetItem(str(s.get("name") or "")))
            self.tbl_watch.setItem(row, 2, QTableWidgetItem(str(s.get("date") or "")))

    def _save_watch(self):
        raw = _read_raw()
        raw["watchlist"] = self.watch
        _write_raw(raw)

    def _add_watch(self, row: int):
        if row < 0:
            self._status("先在左侧股票列表里选一只")
            return
        item = self.tbl_stocks.item(row, 0)
        if item is None:
            return
        code = item.text().strip()
        name_item = self.tbl_stocks.item(row, 1)
        name = name_item.text() if name_item else code
        date = self.de_date.date().toString("yyyy-MM-dd")
        for s in self.watch:
            if s.get("code") != code:
                continue
            if s.get("date") == date:
                self._status(f"{name} {code} 已在自选里（{date}）")
            else:
                s["date"] = date
                self._save_watch()
                self._refresh_watch()
                self._status(f"已把 {name} {code} 的自选日期改为 {date}")
            return
        if len(self.watch) >= WATCH_MAX:
            self._status(f"自选最多 {WATCH_MAX} 只，请先移除")
            return
        self.watch.append({"code": code, "name": name, "date": date})
        self._save_watch()
        self._refresh_watch()
        self._status(f"已加入自选：{name} {code}（{date}）")

    def _remove_watch(self):
        row = self.tbl_watch.currentRow()
        if row < 0 or row >= len(self.watch):
            self._status("先选中自选里的一只")
            return
        s = self.watch.pop(row)
        self._save_watch()
        self._refresh_watch()
        self._status(f"已从自选移除：{s.get('name') or ''} {s.get('code') or ''}")

    def _enter_watch(self, row: int):
        if row < 0 or row >= len(self.watch):
            self._status("先选中自选里的一只")
            return
        stock = dict(self.watch[row])
        if self.session is not None and self.session.get("status") != "ended":
            same = (self.session.get("code") == stock.get("code")
                    and self.session.get("date") == stock.get("date"))
            if same:
                self._load_bars_for(stock, self.session.get("id") or "")
                return
            ret = QMessageBox.question(
                self, "结束当前训练", "当前有一局还没结束，先结算并开始新的？")
            if ret != QMessageBox.Yes:
                return
            self._end_session()
        self._load_bars_for(stock)

    # ---------------- 5 分钟数据 / 开盘 ----------------
    def _load_bars_for(self, stock: dict, resume_sid: str = ""):
        self.stock = stock
        self._resume_sid = resume_sid
        self.lbl_title.setText(f"{stock.get('name') or ''} {stock.get('code') or ''}"
                               f" · {stock.get('date') or ''}")
        self.stack.setCurrentIndex(PAGE_TRADE)
        self.chart.set_loading("正在加载5分钟数据…")
        self.bars, self.days, self.df_min = [], [], None
        self.reveal = 0
        self.session = None
        self._update_actions()
        self._status("正在加载5分钟K线…")
        th = _BarsThread(stock["code"], stock.get("date") or "", self)
        th.ok.connect(self._on_bars)
        th.failed.connect(self._on_bars_failed)
        self._spawn(th)

    def _on_bars(self, payload: dict):
        self.days = payload["days"]
        self.bars = payload["bars"]
        self.prev_close = float(payload["prev_close"])
        self.df_min = pd.DataFrame({
            "date": [b["dt"] for b in self.bars],
            "open": [b["o"] for b in self.bars],
            "close": [b["c"] for b in self.bars],
            "high": [b["h"] for b in self.bars],
            "low": [b["l"] for b in self.bars],
            "volume": [b["v"] for b in self.bars],
        })
        self.reveal = int(payload.get("start") or 0)
        resumed = False
        if self._resume_sid:
            sess = next((s for s in _intraday_sessions(_read_raw())
                         if s.get("id") == self._resume_sid), None)
            self._resume_sid = ""
            if sess is not None:
                self.session = sess
                self.reveal = min(int(sess.get("reveal") or 0),
                                  len(self.bars) - 1)
                resumed = True
        self._render_chart()
        self._update_hud()
        self._update_actions()
        if resumed:
            self._status("已恢复上次训练，可继续「下一根」或接着挂单。")
        else:
            day = (self.stock or {}).get("date") or ""
            self._status(f"载入 {len(self.bars)} 根5分钟K线（{day} 开盘，"
                         f"数据到 {self.days[-1]}），点「开盘」开始。")

    def _on_bars_failed(self, msg: str):
        self.chart.set_loading(f"加载失败：{msg}")
        self._status(f"加载5分钟数据失败：{msg}")

    def _on_open(self):
        if not self.bars:
            self._status("还没有5分钟数据，先返回选股进入个股")
            return
        if self.session is not None and self.session.get("status") != "ended":
            self._play()
            return
        raw = _read_raw()
        base = float(raw.get("capital") or TRAIN_BASE_DEFAULT)
        if not raw.get("capital0"):
            raw["capital0"] = base
        sid = _new_id(raw)
        sess = {"id": sid, "mode": "intraday", "created": time.time(),
                "code": self.stock.get("code") if self.stock else "",
                "name": self.stock.get("name") if self.stock else "",
                "date": self.stock.get("date") if self.stock else "",
                "base": base, "status": "active", "trades": [], "orders": [],
                "days": list(self.days), "bars": len(self.bars), "reveal": 0}
        raw.setdefault("sessions", []).append(sess)
        keep = _intraday_sessions(raw)[-SESSION_MAX:]
        ids = {s.get("id") for s in keep}
        raw["sessions"] = [s for s in raw["sessions"]
                           if s.get("mode") != "intraday"
                           or s.get("id") in ids]
        _write_raw(raw)
        self.session = sess
        self._persist()
        self._refresh_account()
        self._play()
        self._status(f"{sid} 开盘（本金 {_fmt_capital(base)}），"
                     "按5分钟K线推进，可暂停或点「下一根」。")

    # ---------------- 推进 ----------------
    def _play(self):
        if not self.bars or self.session is None:
            return
        if self.session.get("status") == "ended":
            return
        if self.reveal >= len(self.bars) - 1:
            self._status("已经是最后一根K线，可以「结束本局」结算")
            return
        self.timer.start(int(self.cb_speed.currentData() or 1200))
        self.btn_play.setText("暂停")
        self._update_actions()

    def _toggle_play(self):
        if self.timer.isActive():
            self.timer.stop()
            self.btn_play.setText("继续")
            self._update_actions()
            return
        self._play()

    def _on_speed(self):
        if self.timer.isActive():
            self.timer.start(int(self.cb_speed.currentData() or 1200))

    def _advance(self):
        if self.session is None or self.session.get("status") == "ended":
            return
        if not self.bars or self.reveal >= len(self.bars) - 1:
            self.timer.stop()
            self.btn_play.setText("继续")
            self._update_actions()
            return
        prev_day = self.bars[self.reveal]["day"]
        self.reveal += 1
        bar = self.bars[self.reveal]
        if bar["day"] != prev_day:
            self._status(f"进入 {bar['day']}，持仓可卖（T+1）")
            self._fill_sell_at_open(bar)
        self._check_orders(bar)
        self._persist()
        self._render_chart()
        self._update_hud()
        self._update_actions()
        if self.reveal >= len(self.bars) - 1:
            self.timer.stop()
            self.btn_play.setText("继续")
            self._status("本局K线已走完，点「结束本局」结算。")
            self._update_actions()

    # ---------------- 买卖 ----------------
    def _cur_bar(self) -> dict | None:
        if self.bars and 0 <= self.reveal < len(self.bars):
            return self.bars[self.reveal]
        return None

    def _figures(self) -> dict:
        bar = self._cur_bar()
        last = bar["c"] if bar else None
        if self.session is None:
            base = float(_read_raw().get("capital") or TRAIN_BASE_DEFAULT)
            return {"base": base, "cash": base, "shares": 0, "equity": base,
                    "holding": False, "pos": None, "rounds": [],
                    "buy_day": "", "float_pnl": 0.0}
        return _session_figures(self.session, last)

    def _can_sell(self, figs: dict) -> bool:
        bar = self._cur_bar()
        return bool(figs["holding"] and bar
                    and bar["day"] > (figs.get("buy_day") or ""))

    def _meta_inputs(self):
        raw = _read_raw()
        return (_meta_user_opts(raw), _meta_req(raw), _meta_options(raw))

    def _pause_for_dialog(self) -> bool:
        """弹窗期间暂停自动播放，避免价格在填表时继续跑。"""
        if not self.timer.isActive():
            return False
        self.timer.stop()
        self.btn_play.setText("继续")
        self._update_actions()
        return True

    def _resume_after_dialog(self, was_playing: bool):
        if not was_playing:
            return
        if (self.session is not None and self.session.get("status") != "ended"
                and self.bars and self.reveal < len(self.bars) - 1):
            self._play()

    def _begin_buy(self, mode: str):
        figs = self._figures()
        bar = self._cur_bar()
        if self.session is None or self.session.get("status") == "ended":
            self._status("先点「开盘」再买入")
            return
        if bar is None:
            return
        if figs["holding"]:
            self._status("已满仓，先卖出再考虑加仓")
            return
        was = self._pause_for_dialog()
        try:
            opts, req, free = self._meta_inputs()
            price = bar["c"]
            if mode == "now":
                dlg = BuyDialog(self, "主动买入", price, False, figs["cash"],
                                opts, req, free,
                                hint=f"按当前5分钟收盘价 {price:.2f} 成交，"
                                     "T+1 明日可卖。")
                if dlg.exec() != QDialog.Accepted:
                    return
                self._execute_buy(price, dlg.meta(), "now")
                return
            default = round(price * 0.99, 2)
            dlg = BuyDialog(self, "挂单买入", default, True, figs["cash"],
                            opts, req, free,
                            hint="低于现价为回调买入，高于现价为突破买入；"
                                 "未成交的挂单可随时撤单。")
            if dlg.exec() != QDialog.Accepted:
                return
            target = dlg.price()
            kind = "breakout" if target > price else "pullback"
            self._place_order("buy", target, kind, dlg.meta())
        finally:
            self._resume_after_dialog(was)

    def _begin_sell(self, mode: str):
        figs = self._figures()
        bar = self._cur_bar()
        if self.session is None or self.session.get("status") == "ended":
            self._status("当前没有进行中的训练")
            return
        if not figs["holding"]:
            self._status("当前空仓")
            return
        if not self._can_sell(figs) or bar is None:
            self._status("T+1：买入当天不能卖出，到下一交易日才可以")
            return
        was = self._pause_for_dialog()
        try:
            price = bar["c"]
            if mode == "now":
                ret = QMessageBox.question(
                    self, "主动卖出",
                    f"按 {price:.2f} 卖出 {figs['shares']} 股？\n"
                    f"浮动盈亏 {_fmt_money(figs['float_pnl'])}")
                if ret != QMessageBox.Yes:
                    return
                self._execute_sell(price, "now")
                return
            val, ok = QInputDialog.getDouble(
                self, "挂单卖出",
                f"卖出价（现价 {price:.2f}）：\n"
                "当天没成交的话，下一交易日开盘按开盘价卖出",
                round(price * 1.01, 2), 0.01, 1e6, 2)
            if not ok:
                return
            kind = "breakout" if val > price else "pullback"
            self._place_order("sell", float(val), kind, None)
        finally:
            self._resume_after_dialog(was)

    def _place_order(self, action: str, price: float, kind: str,
                     meta: dict | None):
        if self.session is None:
            return
        orders = self.session.setdefault("orders", [])
        if any(o.get("action") == action for o in orders):
            self._status("这一类已有挂单，先撤单再挂")
            return
        order = {"action": action, "price": round(float(price), 2),
                 "kind": kind, "ts": time.time()}
        if meta:
            order["meta"] = meta
        orders.append(order)
        self._persist()
        self._render_chart()
        self._update_hud()
        self._update_actions()
        label = "买入" if action == "buy" else "卖出"
        self._status(f"已挂{label}单 {order['price']:.2f}"
                     f"（{'突破' if kind == 'breakout' else '回调'}触发）")

    @staticmethod
    def _fill_price(order: dict, bar: dict) -> float | None:
        price = float(order.get("price") or 0)
        if price <= 0:
            return None
        if order.get("kind") == "breakout":
            if bar["h"] >= price:
                return max(bar["o"], price)
        elif bar["l"] <= price:
            return min(bar["o"], price)
        return None

    def _fill_sell_at_open(self, bar: dict):
        """挂单卖出当天没成交：下一交易日开盘按开盘价卖出。"""
        if self.session is None or self.session.get("status") == "ended":
            return
        if not any(o.get("action") == "sell"
                   for o in (self.session.get("orders") or [])):
            return
        figs = self._figures()
        # T+1：买入当天不能卖，跨到买入日之后才处理
        if not figs["holding"] or bar["day"] <= (figs.get("buy_day") or ""):
            return
        self._execute_sell(float(bar["o"]), "next_open")

    def _check_orders(self, bar: dict):
        if self.session is None:
            return
        orders = list(self.session.get("orders") or [])
        if not orders:
            return
        for order in orders:
            figs = self._figures()
            if order.get("action") == "buy":
                if figs["holding"]:
                    continue
            else:
                if not figs["holding"] or bar["day"] <= (figs.get("buy_day") or ""):
                    continue
            price = self._fill_price(order, bar)
            if price is None:
                continue
            self.session["orders"] = [o for o in self.session.get("orders") or []
                                      if o is not order]
            if order.get("action") == "buy":
                self._execute_buy(price, order.get("meta"), order.get("kind"))
            else:
                self._execute_sell(price, order.get("kind"))

    def _trade_id(self, action: str) -> str:
        n = len([t for t in (self.session.get("trades") or [])
                 if t.get("action") == action]) + 1
        return f"{self.session['id']}-{'B' if action == 'buy' else 'S'}{n:02d}"

    def _execute_buy(self, price: float, meta: dict | None, auto: str):
        figs = self._figures()
        price = round(float(price), 2)
        qty = int(figs["cash"] / price / 100) * 100 if price > 0 else 0
        if qty <= 0:
            self._status(f"价格 {price:.2f} 时可用资金不足 100 股")
            return
        bar = self._cur_bar()
        trade = {"id": self._trade_id("buy"), "action": "buy",
                 "date": bar["dt"] if bar else "", "price": price,
                 "shares": qty, "ts": time.time(), "auto": auto}
        if meta:
            trade["meta"] = meta
        self.session.setdefault("trades", []).append(trade)
        self.session["orders"] = [o for o in (self.session.get("orders") or [])
                                  if o.get("action") != "buy"]
        self._persist()
        self._render_chart()
        self._update_hud()
        self._update_actions()
        self._status(f"{'挂单成交' if auto != 'now' else '买入'} {qty} 股 "
                     f"@{price:.2f}，成交额 {_fmt_capital(qty * price)}，T+1")

    def _execute_sell(self, price: float, auto: str):
        figs = self._figures()
        qty = int(figs["shares"])
        price = round(float(price), 2)
        if qty <= 0:
            return
        bar = self._cur_bar()
        trade = {"id": self._trade_id("sell"), "action": "sell",
                 "date": bar["dt"] if bar else "", "price": price,
                 "shares": qty, "ts": time.time(), "auto": auto}
        self.session.setdefault("trades", []).append(trade)
        self.session["orders"] = [o for o in (self.session.get("orders") or [])
                                  if o.get("action") != "sell"]
        pnl = qty * (price - float(figs["pos"]["price"])) if figs["pos"] else 0.0
        self._persist()
        self._render_chart()
        self._update_hud()
        self._update_actions()
        label = {"now": "卖出", "next_open": "次日开盘卖出"}.get(auto, "挂单成交")
        self._status(f"{label} {qty} 股 @{price:.2f}，本笔盈亏 {_fmt_money(pnl)}")

    def _drop_order(self):
        if self.session is None:
            return
        if not (self.session.get("orders") or []):
            self._status("当前没有挂单")
            return
        self.session["orders"] = []
        self._persist()
        self._render_chart()
        self._update_hud()
        self._update_actions()
        self._status("已撤单")

    # ---------------- 结算 ----------------
    def _end_session(self):
        if self.session is None:
            return
        if self.session.get("status") == "ended":
            return
        self.timer.stop()
        bar = self._cur_bar()
        figs = self._figures()
        if figs["holding"] and bar is not None:
            self._execute_sell(bar["c"], "settle")
            figs = self._figures()
        equity = round(float(figs["equity"]), 2)
        self.session["status"] = "ended"
        self.session["ended"] = time.time()
        self.session["equity"] = equity
        self.session["reveal"] = self.reveal
        self.session["orders"] = []
        raw = _read_raw()
        raw["capital"] = equity
        _write_raw(raw)
        _flush_raw()
        self._render_chart()
        self._update_hud()
        self._update_actions()
        self._refresh_account()
        pnl = equity - float(self.session.get("base") or TRAIN_BASE_DEFAULT)
        self._status(f"本局结算：资金 {_fmt_capital(equity)}，"
                     f"盈亏 {_fmt_money(pnl)}，已计入账户。")

    def _back_to_pick(self):
        self.timer.stop()
        if self.session is not None and self.session.get("status") != "ended":
            self._persist()
            self._status("已暂停并保存进度，下次进入这只股票可继续，"
                         "结束后资金才入账。")
        self.stack.setCurrentIndex(PAGE_PICK)
        self._refresh_account()
        self._refresh_watch()

    # ---------------- 刷新界面 ----------------
    def _persist(self):
        if self.session is None:
            return
        self.session["reveal"] = self.reveal
        _write_raw(_read_raw())

    def _render_chart(self):
        if not self.bars or self.df_min is None:
            return
        name = (self.stock or {}).get("name") or ""
        code = (self.stock or {}).get("code") or ""
        n = max(1, min(self.reveal + 1, len(self.bars)))
        self.chart.set_min_data(code, name, 5, self.df_min.iloc[:n])
        markers = []
        idx_of = {b["dt"]: i for i, b in enumerate(self.bars)}
        for t in (self.session or {}).get("trades") or []:
            i = idx_of.get(str(t.get("date") or "")[:16])
            if i is None or i > self.reveal:
                continue
            markers.append({"idx": i, "price": t.get("price"),
                            "type": "buy" if t.get("action") == "buy" else "sell"})
        self.chart.set_markers(markers)
        orders = (self.session or {}).get("orders") or []
        if orders:
            od = orders[0]
            self.chart.set_order({"price": od.get("price"),
                                  "type": od.get("kind")})
        else:
            self.chart.set_order(None)
        figs = self._figures()
        if figs["holding"] and figs["pos"]:
            self.chart.set_levels({"buy": figs["pos"]["price"]})
        else:
            self.chart.set_levels(None)

    def _update_hud(self):
        bar = self._cur_bar()
        if bar is None:
            self.lbl_hud.setText("")
            self.lbl_order.setText("")
            return
        figs = self._figures()
        pct = ((bar["c"] / self.prev_close - 1) * 100) if self.prev_close else 0.0
        parts = [f"{bar['dt']}", f"价格 {bar['c']:.2f}", f"涨跌 {pct:+.2f}%",
                 f"可用 {_fmt_capital(figs['cash'])}"]
        if figs["holding"] and figs["pos"]:
            parts.append(f"持仓 {figs['shares']} 股 @{figs['pos']['price']:.2f}")
            parts.append(f"浮动 {_fmt_money(figs['float_pnl'])}")
        else:
            parts.append("空仓")
        parts.append(f"总资产 {_fmt_capital(figs['equity'])}")
        if self.session is not None:
            parts.append(f"局号 {self.session.get('id')}")
        self.lbl_hud.setText("　".join(parts))
        orders = (self.session or {}).get("orders") or []
        if orders:
            od = orders[0]
            label = "买入" if od.get("action") == "buy" else "卖出"
            self.lbl_order.setText(f"挂单：{label} {od.get('price'):.2f}"
                                   f"（{'突破' if od.get('kind') == 'breakout' else '回调'}）")
        else:
            self.lbl_order.setText("")

    def _update_actions(self):
        started = (self.session is not None
                   and self.session.get("status") != "ended")
        figs = self._figures()
        at_end = bool(self.bars) and self.reveal >= len(self.bars) - 1
        self.btn_open.setEnabled(bool(self.bars) and not started)
        self.btn_play.setEnabled(started and not at_end)
        self.btn_next.setEnabled(started and not at_end)
        self.btn_buy.setEnabled(started and not figs["holding"] and not at_end)
        self.btn_order_buy.setEnabled(started and not figs["holding"])
        can_sell = started and self._can_sell(figs)
        self.btn_sell.setEnabled(can_sell and not at_end)
        self.btn_order_sell.setEnabled(can_sell)
        self.btn_drop_order.setEnabled(bool((self.session or {}).get("orders")))
        self.btn_end.setEnabled(started)
        if not self.timer.isActive():
            self.btn_play.setText("继续" if started else "暂停")

    def _refresh_account(self):
        raw = _read_raw()
        info = _account_summary(raw)
        self.lbl_acc_capital.setText(_fmt_capital(info["capital"]))
        self.lbl_acc_profit.setText(_fmt_money(info["profit"]))
        self.lbl_acc_ret.setText(_fmt_pct(info["ret"]))
        self.lbl_acc_win.setText(f"{info['winrate']:.1f}%")
        self.lbl_acc_closed.setText(str(info["closed"]))
        self.lbl_acc_sessions.setText(str(info["sessions"]))
        curve = _account_curve(raw)
        self.curve.set_data(curve["values"], curve["base"])
        sessions = sorted(_intraday_sessions(raw),
                          key=lambda s: s.get("created") or 0, reverse=True)
        self.tbl_acc.setRowCount(0)
        for s in sessions[:20]:
            ended = s.get("status") == "ended"
            equity = float(s.get("equity") or 0) if ended else 0.0
            ret = ((equity / float(s.get("base") or 1)) - 1) * 100 if ended else 0.0
            row = self.tbl_acc.rowCount()
            self.tbl_acc.insertRow(row)
            cells = [str(s.get("id") or ""), str(s.get("date") or ""),
                     f"{s.get('name') or ''} {s.get('code') or ''}".strip(),
                     _fmt_pct(ret) if ended else "—",
                     "已结算" if ended else "进行中"]
            for c, text in enumerate(cells):
                self.tbl_acc.setItem(row, c, QTableWidgetItem(text))

    # ---------------- 建仓设置 / 资金 ----------------
    def _open_meta_opts(self):
        raw = _read_raw()
        dlg = MetaOptsDialog(self, _meta_user_opts(raw), _meta_req(raw))
        if dlg.exec() != QDialog.Accepted:
            return
        _save_meta_user_opts(dlg.get_values())
        _save_meta_req(dlg.get_required())
        self._status("已更新建仓设置（买入时按必填项显示）")

    def _reset_capital(self):
        if self.session is not None and self.session.get("status") != "ended":
            self._status("当前训练未结束，结算后才能重置资金")
            return
        cur = float(_read_raw().get("capital") or TRAIN_BASE_DEFAULT)
        val, ok = QInputDialog.getDouble(self, "重置资金", "账户总资金：",
                                         cur, 1000, 1e9, 0)
        if not ok:
            return
        raw = _read_raw()
        raw["capital"] = float(val)
        raw["capital0"] = float(val)
        _write_raw(raw)
        _flush_raw()
        self._refresh_account()
        self._status(f"账户总资金已重置为 {_fmt_capital(val)}")

    # ---------------- 续训 ----------------
    def _maybe_resume(self):
        sessions = [s for s in _intraday_sessions(_read_raw())
                    if s.get("status") != "ended"]
        if not sessions:
            return
        sess = max(sessions, key=lambda s: s.get("created") or 0)
        box = QMessageBox(self)
        box.setWindowTitle("继续训练")
        box.setText(f"有未结束的训练：{sess.get('name') or ''} "
                    f"{sess.get('code') or ''}（{sess.get('date') or ''}），"
                    "是否继续？")
        yes = box.addButton("继续", QMessageBox.AcceptRole)
        box.addButton("忽略", QMessageBox.RejectRole)
        box.exec()
        if box.clickedButton() is not yes:
            return
        stock = {"code": sess.get("code"), "name": sess.get("name"),
                 "date": sess.get("date")}
        if not stock["code"] or not stock["date"]:
            return
        self._load_bars_for(stock, sess.get("id") or "")

    def closeEvent(self, event):
        self.timer.stop()
        self._persist()
        _flush_raw()
        for th in list(self._threads):
            if th.isRunning():
                th.wait(300)
        self.settings.setValue("train_intraday_geo", self.saveGeometry())
        super().closeEvent(event)
