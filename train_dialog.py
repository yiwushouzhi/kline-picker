"""电脑端双盲 K 线训练。

与手机版训练保持同一套规则：
- 满仓进出，无仓位设置，每笔买入有标识码（T000001-BUY01）
- 买入 / 挂条件单前必须填写建仓记录五项（信号K、走势类型、风险、盈亏比、胜率）
- 买入后必须先设止盈止损才能点「下一日」；已确认的价位只能上移
- 触及止盈止损自动盘中成交；条件单触发后自动买入并要求设止盈止损
- 资金跨局结转，训练历史按每一笔建仓记录，资金曲线按笔
"""
from __future__ import annotations

import json
import math
import os
import random
import threading
import time
from datetime import datetime, timedelta
from collections import Counter

import pandas as pd
from PySide6.QtCore import QDate, QRectF, QSettings, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox,
                               QDateEdit, QDialog, QDoubleSpinBox, QFrame,
                               QGridLayout, QGroupBox, QHBoxLayout,
                               QHeaderView, QLabel, QLineEdit, QMessageBox,
                               QPlainTextEdit, QPushButton, QScrollArea,
                               QSpinBox, QSplitter, QTableWidget,
                               QTableWidgetItem, QVBoxLayout, QWidget)

import data
from chart import KLineChart
from train_store import DeferredWriter

TRAIN_FILE = os.path.join(data.app_data_dir(), "train_sessions.json")
TRAIN_BASE_DEFAULT = 100000      # 默认模拟本金（满仓进出，无需设置仓位）
TRAIN_PRE_BARS_DEFAULT = 60      # 默认起点前预显 K 线数
TRAIN_FWD_BARS_DEFAULT = 120     # 默认起点后至少要有多少根可揭示
TRAIN_MAX_SESSIONS = 1000        # 历史记录上限，超出删最旧
TRAIN_PICK_TRIES = 40            # 随机选股 + 选起点的重试次数
PICK_SECONDS = 25                # 抽取样本的总时长上限（秒），防止一直挂着
TRAIN_HIST_PAGE = 10             # 训练历史每页条数

# 可叠加的指数（代码, 名称, 东财 secid）
INDEX_LIST = [
    ("000001", "上证指数", "1.000001"),
    ("399001", "深证成指", "0.399001"),
    ("399006", "创业板指", "0.399006"),
    ("000300", "沪深300", "1.000300"),
    ("000905", "中证500", "1.000905"),
    ("000688", "科创50", "1.000688"),
]

# 没有历史填写记录时的打底候选
DEFAULT_META = {
    "type": ["突破", "回踩", "反包", "低吸", "半路", "打板", "首板", "趋势"],
    "trend": ["上升趋势", "下降趋势", "横盘震荡", "加速上涨", "缩量回调",
              "放量下跌", "底部反转", "高位滞涨"],
    "risk": ["跌破前低", "放量滞涨", "大盘跳水", "板块退潮", "业绩不及预期",
             "冲高回落"],
    "rr": ["1", "1.5", "2", "2.5", "3", "4"],
    "winrate": ["30", "40", "50", "60", "70", "80"],
}

_lock = threading.RLock()
# 训练历史文件可能到几 MB，反复 json.load 会明显拖慢界面，按 mtime+大小缓存
_read_cache: dict = {"key": None, "data": None}
# 写盘走后台合并线程，避免每一步都同步序列化整份文件导致界面卡顿
_writer = DeferredWriter(TRAIN_FILE, _read_cache)


# ===================== 数据存储与计算（与手机版同规则） =====================

def _read_raw() -> dict:
    with _lock:
        # 写盘改为后台后，磁盘可能暂时落后于内存；只要内存里有数据就直接返回，
        # 不再用文件时间戳校验，否则后台落盘的瞬间会从磁盘重载旧快照覆盖新数据
        d = _read_cache.get("data")
        if d is not None:
            return d
        try:
            with open(TRAIN_FILE, encoding="utf-8") as f:
                d = json.load(f)
        except Exception:  # noqa: BLE001
            return {"seq": 0, "sessions": []}
        if not isinstance(d, dict):
            return {"seq": 0, "sessions": []}
        if not isinstance(d.get("sessions"), list):
            d["sessions"] = []
        if not isinstance(d.get("seq"), int):
            d["seq"] = 0
        _read_cache["data"] = d
        return d


def _write_raw(d: dict):
    """登记写盘：缓存立即生效，真正的序列化放到后台线程合并落盘。

    每一步（下一日 / 买卖 / 设条件单）都调用本函数；若同步 json.dump 整份
    几 MB 的文件，100 局就要约 0.5 秒，是训练卡顿的主因。改为后台写盘后，
    调用方只付出一次 deepcopy 快照的代价（几十毫秒），不再阻塞界面。
    """
    _writer.schedule(d)


def _flush_raw():
    """同步落盘：结束训练 / 删除 / 关闭窗口等关键节点调用，确保不丢数据。"""
    _writer.flush()


def _new_id(raw: dict) -> str:
    raw["seq"] = int(raw.get("seq") or 0) + 1
    return f"T{raw['seq']:06d}"


def _close_price(chart: dict, date: str):
    dates = chart.get("dates") or []
    close = chart.get("close") or []
    if date in dates:
        idx = dates.index(date)
        if idx < len(close) and close[idx] is not None:
            return float(close[idx])
    return None


def _stats(session: dict) -> dict:
    """根据交易记录 + 图表收盘价计算：收益率/收益额/胜率等。"""
    chart = session.get("chart") or {}
    close = chart.get("close") or []
    base = float(session.get("base") or TRAIN_BASE_DEFAULT)
    trades = sorted(session.get("trades") or [],
                    key=lambda t: (t.get("date", ""), t.get("ts", 0)))
    cash = base
    shares = 0.0
    open_pos = None
    closed = []
    last_close = close[-1] if close and close[-1] is not None else None
    if close:
        idx = None
        if session.get("status") != "ended":
            idx = int(chart.get("reveal_end") or 0)
        elif session.get("settle_idx") is not None:
            idx = int(session["settle_idx"])
        if idx is not None:
            idx = max(0, min(len(close) - 1, idx))
            if close[idx] is not None:
                last_close = close[idx]
    for t in trades:
        action = t.get("action")
        price = t.get("price")
        if price is None:
            price = _close_price(chart, t.get("date", ""))
        if price is None or price <= 0:
            continue
        if action == "buy":
            if shares <= 0 and cash > 0:
                shares = cash / price
                open_pos = {"date": t.get("date"), "price": price,
                            "cost": cash, "id": t.get("id")}
                cash = 0.0
        elif action == "sell":
            if shares > 0:
                proceeds = shares * price
                if open_pos:
                    pnl = proceeds - open_pos["cost"]
                    ret = pnl / open_pos["cost"] if open_pos["cost"] else 0.0
                    closed.append({
                        "buy_id": open_pos["id"], "buy_date": open_pos["date"],
                        "sell_date": t.get("date"), "buy_price": open_pos["price"],
                        "sell_price": price, "pnl": pnl, "ret": ret,
                        "win": pnl > 0,
                    })
                cash = proceeds
                shares = 0.0
                open_pos = None
    if shares > 0 and last_close is not None:
        equity = cash + shares * float(last_close)
    else:
        equity = cash
    profit = equity - base
    ret_total = profit / base if base else 0.0
    wins = sum(1 for c in closed if c["win"])
    return {
        "base": base,
        "equity": round(equity, 2),
        "profit": round(profit, 2),
        "return": round(ret_total * 100, 3),
        "holding": shares > 0,
        "open_position": ({"id": open_pos["id"], "date": open_pos["date"],
                           "price": open_pos["price"]} if open_pos else None),
        "trades": len(trades),
        "closed": len(closed),
        "wins": wins,
        "winrate": round(wins / len(closed) * 100, 1) if closed else 0.0,
        "rounds": closed,
    }


def _curve_step(cap: float, r: dict):
    try:
        buy = float(r.get("buy_price") or 0)
    except (TypeError, ValueError):
        buy = 0.0
    if buy <= 0:
        return None
    if r.get("status") == "closed" and r.get("sell_price"):
        try:
            return cap * float(r["sell_price"]) / buy
        except (TypeError, ValueError):
            return None
    try:
        return cap * (1 + float(r.get("ret") or 0) / 100.0)
    except (TypeError, ValueError):
        return None


def _curve_label(r: dict) -> str:
    label = r.get("sell_date") or r.get("buy_date") or ""
    if r.get("status") == "holding":
        label += "（持仓中）"
    return label


def _equity_curve(session: dict) -> dict:
    base = float(session.get("base") or TRAIN_BASE_DEFAULT)
    cap = base
    values = [round(base, 2)]
    labels = ["起点"]
    for r in _rounds(session):
        nxt = _curve_step(cap, r)
        if nxt is None:
            continue
        cap = nxt
        values.append(round(cap, 2))
        labels.append(_curve_label(r))
    return {"base": round(base, 2), "dates": labels, "values": values,
            "trades": len(values) - 1}


def _account_curve(raw: dict) -> dict:
    sessions = sorted(raw.get("sessions") or [],
                      key=lambda s: s.get("created") or 0)
    if not sessions:
        return {"base": float(raw.get("capital") or TRAIN_BASE_DEFAULT),
                "values": [], "dates": [], "trades": 0}
    cap = float(sessions[0].get("base") or TRAIN_BASE_DEFAULT)
    base = cap
    values = [round(cap, 2)]
    labels = ["起点"]
    n_trades = 0
    for s in sessions:
        sb = float(s.get("base") or cap)
        if abs(sb - cap) > 0.01:
            cap = sb
            values.append(round(cap, 2))
            labels.append("本金")
        try:
            rounds = _rounds(s)
        except Exception:  # noqa: BLE001
            continue
        for r in rounds:
            nxt = _curve_step(cap, r)
            if nxt is None:
                continue
            cap = nxt
            values.append(round(cap, 2))
            labels.append(_curve_label(r))
            n_trades += 1
    return {"base": round(base, 2), "dates": labels, "values": values,
            "trades": n_trades}


def _meta_options(raw: dict, limit: int = 8) -> dict:
    """建仓记录下拉候选：历史上填得最多的 8 条。"""
    cnt = {"type": Counter(), "trend": Counter(), "risk": Counter(),
           "rr": Counter(), "winrate": Counter()}
    for s in raw.get("sessions") or []:
        for t in s.get("trades") or []:
            m = t.get("meta")
            if not m:
                continue
            for k in ("type", "trend", "risk"):
                v = m.get(k)
                if isinstance(v, str) and v.strip():
                    cnt[k][v.strip()] += 1
            for k in ("rr", "winrate"):
                v = m.get(k)
                if v is None or v == "":
                    continue
                try:
                    f = float(v)
                except (TypeError, ValueError):
                    continue
                cnt[k][f"{f:g}"] += 1
    out = {}
    for k, c in cnt.items():
        top = sorted(c.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
        out[k] = [v for v, _ in top]
    return out


def _meta_user_opts(raw: dict) -> dict:
    """用户在正式训练前设置的下拉候选：信号K、走势类型、风险。

    未设置时返回空 dict，调用方用 DEFAULT_META 打底。只返回非空去重后的
    列表，每项最长 24 字，每类最多 40 项。
    """
    mo = raw.get("meta_opts")
    if not isinstance(mo, dict):
        return {}
    out: dict = {}
    for k in ("type", "trend", "risk"):
        vals = mo.get(k)
        if not isinstance(vals, list):
            continue
        seen: list = []
        for v in vals:
            s = str(v).strip()[:24]
            if s and s not in seen:
                seen.append(s)
        if seen:
            out[k] = seen[:40]
    return out


def _save_meta_user_opts(opts: dict):
    """把用户设置的下拉候选写回 train_sessions.json 的顶层 meta_opts。"""
    raw = _read_raw()
    clean: dict = {}
    for k in ("type", "trend", "risk"):
        vals = opts.get(k)
        if not isinstance(vals, list):
            continue
        seen: list = []
        for v in vals:
            s = str(v).strip()[:24]
            if s and s not in seen:
                seen.append(s)
        clean[k] = seen[:40]
    raw["meta_opts"] = clean
    _write_raw(raw)


# 建仓记录五项：是否必填可在「候选设置」里改，不必填的不出现在训练界面
META_KEYS = ("type", "trend", "risk", "rr", "winrate")
META_CAPS = {"type": "信号K", "trend": "走势类型", "risk": "风险",
             "rr": "盈亏比", "winrate": "胜率"}


def _meta_req(raw: dict) -> dict:
    """五项建仓记录是否必填；未设置时默认全部必填（与原行为一致）。"""
    m = raw.get("meta_req") if isinstance(raw, dict) else None
    out = {}
    for k in META_KEYS:
        v = m.get(k) if isinstance(m, dict) else None
        out[k] = True if v is None else bool(v)
    return out


def _save_meta_req(req: dict):
    raw = _read_raw()
    raw["meta_req"] = {k: bool(req.get(k, True)) for k in META_KEYS}
    _write_raw(raw)


def _meta_clean(raw):
    """建仓记录：信号K、走势类型、风险、盈亏比、胜率。"""
    if not isinstance(raw, dict):
        return None
    out = {}
    for k, limit in (("type", 24), ("trend", 24), ("risk", 200)):
        v = raw.get(k)
        if isinstance(v, str) and v.strip():
            out[k] = v.strip()[:limit]
    for k in ("rr", "winrate"):
        v = raw.get(k)
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if 0 <= f < 1e6:
            out[k] = round(f, 2)
    return out or None


def _auto_buy(session: dict, old_idx: int, new_idx: int):
    """条件单：新揭示的K线逐根检查触发价，满足条件即满仓买入。"""
    order = session.get("order")
    if not isinstance(order, dict):
        return None
    kind = order.get("type")
    try:
        trig = float(order.get("price") or 0)
    except (TypeError, ValueError):
        return None
    if trig <= 0 or kind not in ("breakout", "pullback"):
        return None
    if _stats(session).get("holding"):
        return None
    chart = session.get("chart") or {}
    dates = chart.get("dates") or []
    for i in range(old_idx + 1, new_idx + 1):
        if i >= len(dates):
            break
        o = chart["open"][i]
        h = chart["high"][i]
        lo = chart["low"][i]
        if o is None or h is None or lo is None:
            continue
        price = None
        if kind == "breakout" and float(h) >= trig:
            price = max(float(o), trig)
        elif kind == "pullback" and float(lo) <= trig:
            price = min(float(o), trig)
        if price is None:
            continue
        n = len([t for t in session.get("trades") or []
                 if t.get("action") == "buy"]) + 1
        tid = f"{session['id']}-BUY{n:02d}"
        trade = {"id": tid, "action": "buy", "date": dates[i],
                 "price": round(price, 3), "ts": time.time(), "auto": "order"}
        if order.get("meta"):
            trade["meta"] = order["meta"]
        session.setdefault("trades", []).append(trade)
        session.pop("order", None)
        chart["reveal_end"] = i
        return {"kind": "order", "date": dates[i], "price": round(price, 3),
                "trade_id": tid, "order_type": kind}
    return None


def _auto_execute(session: dict, old_idx: int, new_idx: int):
    """新揭示的K线逐根检查：盘中触及止损/止盈即按该价位成交（止损优先）。"""
    chart = session.get("chart") or {}
    dates = chart.get("dates") or []
    open_p = _stats(session).get("open_position")
    if not open_p:
        return None
    trade = next((t for t in session.get("trades") or []
                  if t.get("id") == open_p.get("id")), None)
    if trade is None:
        return None
    take = trade.get("take_profit")
    stop = trade.get("stop_loss")
    if take is None and stop is None:
        return None
    # T+1：买入当天不能卖出（含条件单成交当日），跳过买入K线及之前
    buy_idx = dates.index(open_p["date"]) if open_p.get("date") in dates else -1
    for i in range(old_idx + 1, new_idx + 1):
        if i >= len(dates):
            break
        if i <= buy_idx:
            continue
        o = chart["open"][i]
        h = chart["high"][i]
        lo = chart["low"][i]
        if o is None or h is None or lo is None:
            continue
        hit = None
        if stop is not None and float(lo) <= float(stop):
            px = min(float(o), float(stop))
            hit = ("stop", px)
        elif take is not None and float(h) >= float(take):
            px = max(float(o), float(take))
            hit = ("take", px)
        if hit:
            kind, price = hit
            session.setdefault("trades", []).append({
                "id": f"{trade['id']}-AUTO",
                "action": "sell",
                "date": dates[i],
                "price": round(price, 3),
                "ts": time.time(),
                "auto": kind,
            })
            chart["reveal_end"] = i
            return {"kind": kind, "date": dates[i],
                    "price": round(price, 3), "trade_id": trade["id"]}
    return None


def _settle_at_last_bar(session: dict):
    """K线已到底：持仓按最后一根（结束日）收盘价结算卖出。"""
    chart = session.get("chart") or {}
    dates = chart.get("dates") or []
    close = chart.get("close") or []
    if not dates:
        return None
    if not _stats(session).get("open_position"):
        return None
    idx = len(dates) - 1
    if int(chart.get("reveal_end") or 0) < idx:
        return None
    if idx >= len(close) or close[idx] is None:
        return None
    price = float(close[idx])
    if price <= 0:
        return None
    trades = session.setdefault("trades", [])
    n = len([t for t in trades if t.get("action") == "sell"]) + 1
    trades.append({
        "id": f"{session['id']}-SELL{n:02d}",
        "action": "sell",
        "date": dates[idx],
        "price": round(price, 3),
        "ts": time.time(),
        "auto": "settle",
    })
    chart["reveal_end"] = idx
    return {"date": dates[idx], "price": round(price, 3)}


def _rounds(session: dict) -> list:
    """把一次训练拆成「每一笔建仓」的记录。"""
    st = _stats(session)
    ended = session.get("status") == "ended"
    chart = session.get("chart") or {}
    close = chart.get("close") or []
    ts_map = {t.get("id"): t.get("ts") for t in (session.get("trades") or [])}
    buy_map = {t.get("id"): t for t in (session.get("trades") or [])
               if t.get("action") == "buy"}
    base = st["base"]
    rows = []
    for r in st["rounds"]:
        bt = buy_map.get(r["buy_id"]) or {}
        rows.append({
            "id": r["buy_id"],
            "session_id": session.get("id"),
            "buy_date": r["buy_date"],
            "buy_price": r["buy_price"],
            "take_profit": bt.get("take_profit"),
            "stop_loss": bt.get("stop_loss"),
            "meta": bt.get("meta") or {},
            "note": bt.get("note") or "",
            "sell_date": r["sell_date"],
            "sell_price": r["sell_price"],
            "pnl": round(r["pnl"], 2),
            "ret": round(r["ret"] * 100, 2),
            "status": "closed",
            "created": ts_map.get(r["buy_id"]) or session.get("created") or 0,
            "name": session.get("name") if ended else "",
            "code": session.get("code") if ended else "",
        })
    op = st.get("open_position")
    if op:
        rev = int(chart.get("reveal_end") or 0)
        last = None
        if 0 <= rev < len(close) and close[rev] is not None:
            last = float(close[rev])
        elif close and close[-1] is not None:
            last = float(close[-1])
        pnl = ret = 0.0
        if last and op["price"]:
            shares = base / op["price"]
            pnl = (last - op["price"]) * shares
            ret = (last / op["price"] - 1) * 100
        rows.append({
            "id": op["id"],
            "session_id": session.get("id"),
            "buy_date": op["date"],
            "buy_price": op["price"],
            "take_profit": (buy_map.get(op["id"]) or {}).get("take_profit"),
            "stop_loss": (buy_map.get(op["id"]) or {}).get("stop_loss"),
            "meta": (buy_map.get(op["id"]) or {}).get("meta") or {},
            "note": (buy_map.get(op["id"]) or {}).get("note") or "",
            "sell_date": "",
            "sell_price": None,
            "pnl": round(pnl, 2),
            "ret": round(ret, 2),
            "status": "holding",
            "created": ts_map.get(op["id"]) or session.get("created") or 0,
            "name": session.get("name") if ended else "",
            "code": session.get("code") if ended else "",
        })
    return rows


def _round_public(session: dict, buy_id: str, post_bars: int = 5) -> dict:
    """单笔建仓回放：返回 {session, round, chart}。"""
    ended = session.get("status") == "ended"
    chart = dict(session.get("chart") or {})
    dates = chart.get("dates") or []
    trades = session.get("trades") or []
    buy = next((t for t in trades if t.get("id") == buy_id), None)
    if buy is None or buy.get("date") not in dates:
        raise KeyError("建仓记录不存在")
    buy_idx = dates.index(buy["date"])
    sell = None
    for t in trades:
        if t.get("action") == "sell" and t.get("date") in dates:
            if dates.index(t["date"]) > buy_idx:
                if sell is None or dates.index(t["date"]) < dates.index(sell["date"]):
                    sell = t
    sell_idx = dates.index(sell["date"]) if sell else None
    n = len(dates)
    if ended:
        reveal_end = n - 1 if sell_idx is None else min(sell_idx + post_bars, n - 1)
    else:
        cap = int(chart.get("reveal_end") or 0)
        reveal_end = cap if sell_idx is None else min(sell_idx + post_bars, cap)
    chart["reveal_end"] = max(buy_idx, reveal_end)
    chart["match_idx"] = buy_idx
    markers = [{"idx": buy_idx, "price": buy["price"], "type": "buy"}]
    if sell is not None:
        markers.append({"idx": sell_idx, "price": sell["price"], "type": "sell"})
    chart["markers"] = markers
    sess = {"id": session.get("id"), "start_date": session.get("start_date"),
            "base": _stats(session)["base"], "status": session.get("status")}
    if ended:
        sess["code"] = session.get("code")
        sess["name"] = session.get("name")
    row = next((r for r in _rounds(session) if r["id"] == buy_id), None)
    return {"session": sess, "round": row, "chart": chart}


def _num_list(values, digits: int = 3) -> list:
    out = []
    for v in values:
        try:
            f = float(v)
        except (TypeError, ValueError):
            out.append(None)
            continue
        out.append(None if math.isnan(f) else round(f, digits))
    return out


def _kline_payload(code: str, name: str, start_date: str, pre_bars: int,
                   forward_days: int, mas: list, date_end: str = "") -> tuple[dict, int]:
    """取训练用 K线，揭示只到起点（双盲）。"""
    ref = datetime.strptime(start_date, "%Y-%m-%d")
    beg = (ref - timedelta(days=max(700, pre_bars * 3))).strftime("%Y%m%d")
    tail = ref
    if date_end:
        try:
            tail = max(tail, datetime.strptime(date_end, "%Y-%m-%d"))
        except ValueError:
            tail = ref
    end_dt = min(datetime.now(),
                 tail + timedelta(days=max(200, forward_days * 2)))
    end = end_dt.strftime("%Y%m%d")
    df = data.fetch_kline(code, beg, end)
    if df is None or df.empty:
        raise RuntimeError("无K线数据")
    df = data.ensure_today_bar(df, code, end)
    df = data.add_ma(df, windows=tuple(mas))
    dates = [str(x)[:10] for x in df["date"]]
    match_idx = -1
    for i in range(len(dates)):
        if dates[i] == start_date:
            match_idx = i
            break
    if match_idx < 0:
        for i in range(len(dates) - 1, -1, -1):
            if dates[i] <= start_date:
                match_idx = i
                break
    if match_idx < 0:
        raise RuntimeError("起点日期不在数据范围内")
    if match_idx < pre_bars:
        raise RuntimeError("历史K线不足")
    if len(dates) - 1 - match_idx < forward_days:
        raise RuntimeError("后续K线不足")
    start = max(0, match_idx - pre_bars)
    d = df.iloc[start:].reset_index(drop=True)
    dates = dates[start:]
    out = {
        "code": code, "name": name, "dates": dates,
        "match_idx": match_idx - start,
        "reveal_end": match_idx - start,
        "match_date": start_date,
        "source": str(df.attrs.get("source") or ""),
        "mas": list(mas),
        "open": _num_list(d["open"]), "high": _num_list(d["high"]),
        "low": _num_list(d["low"]), "close": _num_list(d["close"]),
        "volume": _num_list(d["volume"], 0),
        "pct": _num_list(d["pct"], 2) if "pct" in d.columns else [],
        "turnover": _num_list(d["turnover"], 2) if "turnover" in d.columns else [],
    }
    for w in mas:
        out[f"ma{w}"] = _num_list(d[f"ma{w}"])
    return out, match_idx


def _pick_sample(pool: dict, date_start: str, date_end: str, pre_bars: int,
                 forward_days: int, mas: list) -> dict:
    """随机选股 + 在日期范围内随机选起点，返回 {stock, chart}。"""
    if pool.get("mode") == "custom":
        codes = [str(c).strip() for c in (pool.get("codes") or [])
                 if str(c).strip().isdigit() and len(str(c).strip()) == 6]
        stocks = [{"code": c, "name": data.fetch_names([c]).get(c, c)}
                  for c in codes]
    elif pool.get("mode") == "all":
        stocks = data.filter_universe(data.fetch_all_ashare(),
                                      pool.get("exclude") or {})
    else:
        stocks = data.fetch_stock_list(int(pool.get("n", 300)))
    if not stocks:
        raise RuntimeError("股票池为空")
    rng = random.Random()
    tried = set()
    # 逐只取数在数据源限流时会很慢，设总时长上限，避免一直卡在「正在抽取样本」
    deadline = time.monotonic() + PICK_SECONDS
    for _ in range(TRAIN_PICK_TRIES):
        if time.monotonic() > deadline:
            break
        avail = [s for s in stocks if s["code"] not in tried]
        if not avail:
            break
        stock = rng.choice(avail)
        tried.add(stock["code"])
        try:
            chart, _mi = _kline_payload(stock["code"], stock["name"], date_start,
                                        pre_bars, forward_days, mas, date_end)
        except Exception:  # noqa: BLE001
            continue
        dates = chart["dates"]
        candidates = [i for i, dt in enumerate(dates)
                      if date_start <= dt <= date_end
                      and i >= pre_bars
                      and len(dates) - 1 - i >= forward_days]
        if not candidates:
            continue
        target = rng.choice(candidates)
        start_i = max(0, target - pre_bars)
        end_i = min(len(dates), target + forward_days + 1)
        off = start_i
        out = {
            "code": stock["code"], "name": stock["name"],
            "dates": dates[start_i:end_i],
            "match_idx": target - off, "reveal_end": target - off,
            "match_date": dates[target],
            "source": chart.get("source") or "", "mas": list(mas),
        }
        for k in ("open", "high", "low", "close", "volume", "pct", "turnover"):
            if chart.get(k):
                out[k] = chart[k][off:end_i]
        for w in mas:
            k = f"ma{w}"
            if chart.get(k):
                out[k] = chart[k][off:end_i]
        return {"stock": stock, "chart": out}
    if time.monotonic() > deadline:
        raise RuntimeError("取数超时（网络较慢或该日期段数据不足），请重试或调整日期范围")
    raise RuntimeError("未能选出满足条件的样本，请扩大日期范围或股票池")


# ===================== 线程 =====================

class SampleThread(QThread):
    """后台抽取训练样本（取数较慢，避免卡界面）。"""
    ok = Signal(dict)
    failed = Signal(str)

    def __init__(self, pool: dict, date_start: str, date_end: str,
                 pre_bars: int, forward_days: int, mas: list, parent=None):
        super().__init__(parent)
        self._args = (pool, date_start, date_end, pre_bars, forward_days, mas)

    def run(self):
        try:
            sample = _pick_sample(*self._args)
        except Exception as e:  # noqa: BLE001
            self.failed.emit(str(e))
            return
        self.ok.emit(sample)


class OverlayThread(QThread):
    ok = Signal(object)
    failed = Signal(str)

    def __init__(self, code: str, name: str, secid: str, beg: str,
                 end: str, parent=None):
        super().__init__(parent)
        self._args = (code, name, secid, beg, end)

    def run(self):
        code, name, secid, beg, end = self._args
        try:
            df = data.fetch_kline(code, beg, end, secid=secid)
        except Exception as e:  # noqa: BLE001
            self.failed.emit(str(e))
            return
        if df is None or df.empty:
            self.failed.emit("无数据")
            return
        self.ok.emit({"code": code, "name": name, "df": df})


# ===================== 资金曲线 =====================

class EquityCurve(QWidget):
    """按每一笔交易（建仓→平仓）绘制的资金成长曲线。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(90)
        self._values: list[float] = []
        self._base = 0.0
        self._bg = QColor("#151a22")
        self._text = QColor("#8b93a3")
        self._up = QColor("#e2575f")
        self._down = QColor("#2fa88a")

    def set_bg(self, color: str):
        self._bg = QColor(color)
        self.update()

    def set_data(self, values: list, base: float = 0.0):
        self._values = [float(v) for v in (values or [])]
        if base:
            self._base = float(base)
        elif self._values:
            self._base = self._values[0]
        self.update()

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.fillRect(self.rect(), self._bg)
        r = QRectF(10, 10, max(10, self.width() - 20), max(10, self.height() - 20))
        if len(self._values) < 2:
            p.setPen(self._text)
            p.drawText(r, Qt.AlignCenter, "暂无资金曲线")
            p.end()
            return
        vals = self._values + [self._base]
        lo, hi = min(vals), max(vals)
        if math.isclose(hi, lo):
            hi = lo + 1
        pad = (hi - lo) * 0.1
        lo, hi = lo - pad, hi + pad

        def y(v):
            return r.bottom() - (v - lo) / (hi - lo) * r.height()

        p.setPen(QPen(self._text, 1, Qt.DashLine))
        p.drawLine(r.left(), y(self._base), r.right(), y(self._base))
        color = self._up if self._values[-1] >= self._values[0] else self._down
        p.setPen(QPen(color, 1.6))
        step = r.width() / max(1, len(self._values) - 1)
        pts = [(r.left() + i * step, y(v)) for i, v in enumerate(self._values)]
        for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
            p.drawLine(int(x1), int(y1), int(x2), int(y2))
        p.setBrush(color)
        p.setPen(Qt.NoPen)
        for x, yy in pts[-1:]:
            p.drawEllipse(QRectF(x - 3, yy - 3, 6, 6))
        p.setPen(self._text)
        p.drawText(QRectF(r.left(), r.top(), r.width(), 16), Qt.AlignLeft,
                   _fmt_capital(hi))
        p.drawText(QRectF(r.left(), r.bottom() - 16, r.width(), 16),
                   Qt.AlignLeft, _fmt_capital(lo))
        p.end()


# ===================== 格式化 =====================

def _fmt_money(v) -> str:
    try:
        x = float(v)
    except (TypeError, ValueError):
        x = 0.0
    n = abs(x)
    if n >= 1e8:
        s = f"{x / 1e8:.2f}亿"
    elif n >= 1e4:
        s = f"{x / 1e4:.2f}万"
    else:
        s = f"{int(x)}"
    return ("+" if x >= 0 else "") + s


def _fmt_pct(v) -> str:
    try:
        x = float(v)
    except (TypeError, ValueError):
        x = 0.0
    return f"{'+' if x >= 0 else ''}{x:.2f}%"


def _fmt_capital(v) -> str:
    try:
        x = float(v)
    except (TypeError, ValueError):
        x = 0.0
    n = abs(x)
    if n >= 1e8:
        return f"{x / 1e8:.2f}亿"
    if n >= 1e4:
        return f"{x / 1e4:.2f}万"
    return f"{round(x, 2):g}"


class MetaOptsDialog(QDialog):
    """设置建仓五项是否必填，以及信号K / 走势类型 / 风险的候选。"""
    FIELDS = (("type", "信号K"), ("trend", "走势类型"), ("risk", "风险"))

    def __init__(self, parent, user: dict, req: dict | None = None):
        super().__init__(parent)
        self.setWindowTitle("建仓设置")
        self.resize(440, 620)
        req = req or {}
        v = QVBoxLayout(self)
        hint = QLabel("取消勾选「必填」的项，训练时不会出现在建仓记录里。"
                      "候选项每行一个，空行忽略；未填写的类别自动用默认候选。")
        hint.setStyleSheet("color:#8b93a3;")
        hint.setWordWrap(True)
        v.addWidget(hint)

        rg = QGridLayout()
        rg.setHorizontalSpacing(8)
        rg.setVerticalSpacing(4)
        self.req_boxes = {}
        for i, key in enumerate(META_KEYS):
            cap = META_CAPS[key]
            rg.addWidget(QLabel(cap), i // 2, (i % 2) * 2)
            chk = QCheckBox("必填")
            chk.setChecked(bool(req.get(key, True)))
            rg.addWidget(chk, i // 2, (i % 2) * 2 + 1)
            self.req_boxes[key] = chk
        rg.setColumnStretch(1, 1)
        rg.setColumnStretch(3, 1)
        v.addLayout(rg)

        self.editors = {}
        for key, cap in self.FIELDS:
            v.addWidget(QLabel(f"{cap}候选"))
            ed = QPlainTextEdit()
            ed.setPlaceholderText("每行一个，例如 突破")
            ed.setPlainText("\n".join(user.get(key) or []))
            v.addWidget(ed, 1)
            self.editors[key] = ed
        btns = QHBoxLayout()
        btns.addStretch(1)
        ok = QPushButton("保存")
        cancel = QPushButton("取消")
        btns.addWidget(ok)
        btns.addWidget(cancel)
        v.addLayout(btns)
        ok.clicked.connect(self.accept)
        cancel.clicked.connect(self.reject)

    def get_values(self) -> dict:
        out: dict = {}
        for key, ed in self.editors.items():
            vals: list = []
            for line in ed.toPlainText().splitlines():
                s = line.strip()
                if s and s not in vals:
                    vals.append(s)
            out[key] = vals[:40]
        return out

    def get_required(self) -> dict:
        return {k: bool(box.isChecked()) for k, box in self.req_boxes.items()}


# ===================== 训练窗口 =====================

class TrainDialog(QDialog):
    def __init__(self, parent=None, settings: QSettings | None = None):
        super().__init__(parent)
        self.setWindowTitle("双盲K线训练")
        self.setMinimumSize(860, 520)
        self.settings = settings or QSettings("StockPicker", "StockPicker")
        self.session: dict | None = None
        self.chart_data: dict | None = None
        self.active = False
        self.holding = False
        self.rounds: list = []
        self.capital = TRAIN_BASE_DEFAULT
        self.need_levels = False
        self.level_editing = False
        self.level_mode = ""
        self.pending_trade = None
        self.order_editing = False
        self.meta_editing = False
        self.meta_mode = ""
        self.meta_draft: dict = {}
        self.order_type = "breakout"
        self.order_price = 0.0
        self.replaying = False
        self.replay_idx = -1
        self.replay_id = ""
        self.replay_meta: dict = {}
        self._hist_page = 1
        self._curve_mode = "account"
        self._start_thread: SampleThread | None = None
        self._overlay_thread: OverlayThread | None = None
        self._meta_req: dict = {k: True for k in META_KEYS}
        self._build_ui()
        self._style_chart()
        self._restore_geometry()
        self._apply_saved_config()
        self._fill_meta_options()
        self._apply_meta_req()
        self.reload_history()
        QTimer.singleShot(0, self._maybe_resume)

    # ---------------- 界面 ----------------
    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 6)
        root.setSpacing(6)

        top = QHBoxLayout()
        self.btn_toggle_cfg = QPushButton("收起配置")
        self.btn_toggle_cfg.setCheckable(True)
        self.btn_toggle_cfg.setChecked(True)
        self.btn_toggle_cfg.toggled.connect(self._toggle_config)
        top.addWidget(self.btn_toggle_cfg)
        top.addStretch(1)
        top.addWidget(QLabel("账户总资金"))
        self.lbl_capital = QLabel("—")
        f = self.lbl_capital.font()
        f.setBold(True)
        self.lbl_capital.setFont(f)
        top.addWidget(self.lbl_capital)
        self.btn_reset = QPushButton("重置资金")
        top.addWidget(self.btn_reset)
        self.btn_meta_opts = QPushButton("建仓设置")
        top.addWidget(self.btn_meta_opts)
        self.btn_start = QPushButton("开始训练")
        top.addWidget(self.btn_start)
        self.btn_end = QPushButton("结束并揭晓")
        top.addWidget(self.btn_end)
        root.addLayout(top)

        # ---- 训练配置 ----
        self.grp_cfg = QGroupBox("训练配置")
        g = QGridLayout(self.grp_cfg)
        g.setHorizontalSpacing(8)
        g.setVerticalSpacing(6)
        g.addWidget(QLabel("股票池"), 0, 0)
        self.cb_pool = QComboBox()
        self.cb_pool.addItem("随机 300 只", "random")
        self.cb_pool.addItem("全部 A 股", "all")
        self.cb_pool.addItem("自定义代码", "custom")
        g.addWidget(self.cb_pool, 0, 1)
        self.ed_codes = QLineEdit()
        self.ed_codes.setPlaceholderText("如 600000,000001（逗号分隔）")
        g.addWidget(self.ed_codes, 0, 2, 1, 3)
        self.chk_st = QCheckBox("排除 ST")
        self.chk_kc = QCheckBox("排除科创")
        self.chk_cy = QCheckBox("排除创业")
        self.chk_bj = QCheckBox("排除北交")
        for i, w in enumerate((self.chk_st, self.chk_kc, self.chk_cy, self.chk_bj)):
            w.setChecked(True)
            g.addWidget(w, 1, i + 1)
        g.addWidget(QLabel("起点范围"), 2, 0)
        dates = QHBoxLayout()
        self.de_start = QDateEdit()
        self.de_start.setCalendarPopup(True)
        self.de_start.setDisplayFormat("yyyy-MM-dd")
        self.de_start.setDate(QDate.currentDate().addYears(-3))
        self.de_end = QDateEdit()
        self.de_end.setCalendarPopup(True)
        self.de_end.setDisplayFormat("yyyy-MM-dd")
        self.de_end.setDate(QDate.currentDate())
        dates.addWidget(self.de_start)
        dates.addWidget(QLabel("至"))
        dates.addWidget(self.de_end)
        dates.addStretch(1)
        g.addLayout(dates, 2, 1, 1, 4)
        g.addWidget(QLabel("预显K线"), 3, 0)
        self.sp_pre = QSpinBox()
        self.sp_pre.setRange(10, 400)
        self.sp_pre.setValue(TRAIN_PRE_BARS_DEFAULT)
        g.addWidget(self.sp_pre, 3, 1)
        g.addWidget(QLabel("至少可揭示"), 3, 2)
        self.sp_fwd = QSpinBox()
        self.sp_fwd.setRange(20, 600)
        self.sp_fwd.setValue(TRAIN_FWD_BARS_DEFAULT)
        g.addWidget(self.sp_fwd, 3, 3)
        g.addWidget(QLabel("本金"), 4, 0)
        self.sp_base = QDoubleSpinBox()
        self.sp_base.setRange(1000, 1e9)
        self.sp_base.setDecimals(0)
        self.sp_base.setSingleStep(10000)
        self.sp_base.setValue(TRAIN_BASE_DEFAULT)
        g.addWidget(self.sp_base, 4, 1)
        hint = QLabel("新一局自动沿用账户总资金（上一局结算后结转）")
        hint.setStyleSheet("color:#8b93a3;")
        g.addWidget(hint, 4, 2, 1, 3)
        self.chk_save_cfg = QCheckBox("记住这套配置（下次自动带出）")
        self.chk_save_cfg.setChecked(True)
        g.addWidget(self.chk_save_cfg, 5, 1, 1, 4)
        root.addWidget(self.grp_cfg)
        self.cb_pool.currentIndexChanged.connect(
            lambda _i=0: self._sync_pool_enabled())
        self._sync_pool_enabled()

        # ---- 主体：图 + 操作 + 右侧统计/历史/曲线 ----
        split = QSplitter(Qt.Horizontal)
        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        lv.setSpacing(4)

        bar = QHBoxLayout()
        self.btn_buy = QPushButton("买入")
        self.btn_sell = QPushButton("卖出")
        self.btn_order = QPushButton("条件单")
        self.btn_next = QPushButton("下一日")
        self.btn_trail = QPushButton("止盈止损调整")
        for w in (self.btn_buy, self.btn_sell, self.btn_order, self.btn_next):
            w.setMinimumWidth(74)
        bar.addWidget(self.btn_buy)
        bar.addWidget(self.btn_sell)
        bar.addWidget(self.btn_order)
        bar.addWidget(self.btn_next)
        bar.addWidget(self.btn_trail)
        bar.addSpacing(16)
        bar.addWidget(QLabel("叠加"))
        self.cb_overlay = QComboBox()
        self.cb_overlay.addItem("不叠加", None)
        for code, name, secid in INDEX_LIST:
            self.cb_overlay.addItem(f"指数：{name}", (code, name, secid))
        bar.addWidget(self.cb_overlay)
        bar.addStretch(1)
        lv.addLayout(bar)

        self.lbl_hud = QLabel("")
        self.lbl_hud.setWordWrap(True)
        lv.addWidget(self.lbl_hud)

        self.chart = KLineChart()
        # 内嵌窗口按更小的最小尺寸，保证小屏幕上窗口能缩下来
        self.chart.setMinimumSize(360, 220)
        lv.addWidget(self.chart, 1)

        # 历史回放笔记：跟随当前建仓记录保存
        self.note_bar = QGroupBox("复盘笔记")
        nh = QHBoxLayout(self.note_bar)
        self.ed_round_note = QPlainTextEdit()
        self.ed_round_note.setPlaceholderText(
            "记录这笔交易的判断、执行与改进，最多 2000 字")
        self.ed_round_note.setMaximumHeight(110)
        nh.addWidget(self.ed_round_note, 1)
        self.btn_note_save = QPushButton("保存笔记")
        nh.addWidget(self.btn_note_save, 0, Qt.AlignBottom)
        self.note_bar.hide()
        lv.addWidget(self.note_bar)

        # 止盈止损编辑条
        self.level_bar = QWidget()
        lh = QHBoxLayout(self.level_bar)
        lh.setContentsMargins(0, 0, 0, 0)
        lh.addWidget(QLabel("止盈"))
        self.btn_take_minus = QPushButton("-")
        self.lbl_take_val = QLabel("—")
        self.btn_take_plus = QPushButton("+")
        lh.addWidget(self.btn_take_minus)
        lh.addWidget(self.lbl_take_val)
        lh.addWidget(self.btn_take_plus)
        lh.addSpacing(12)
        lh.addWidget(QLabel("止损"))
        self.btn_stop_minus = QPushButton("-")
        self.lbl_stop_val = QLabel("—")
        self.btn_stop_plus = QPushButton("+")
        lh.addWidget(self.btn_stop_minus)
        lh.addWidget(self.lbl_stop_val)
        lh.addWidget(self.btn_stop_plus)
        lh.addSpacing(12)
        self.btn_level_ok = QPushButton("确认")
        self.btn_level_cancel = QPushButton("取消")
        lh.addWidget(self.btn_level_ok)
        lh.addWidget(self.btn_level_cancel)
        lh.addStretch(1)
        self.level_bar.hide()
        lv.addWidget(self.level_bar)
        for btn in (self.btn_take_minus, self.btn_take_plus,
                    self.btn_stop_minus, self.btn_stop_plus):
            btn.setAutoRepeat(True)
            btn.setAutoRepeatDelay(380)
            btn.setAutoRepeatInterval(90)
            btn.setMaximumWidth(34)

        # 建仓记录表单（哪些项需要填写由「候选设置」决定）
        self.meta_bar = QGroupBox("建仓记录")
        mg = QGridLayout(self.meta_bar)
        self.lbl_m_type = QLabel("信号K")
        mg.addWidget(self.lbl_m_type, 0, 0)
        self.cb_m_type = QComboBox()
        mg.addWidget(self.cb_m_type, 0, 1)
        self.lbl_m_trend = QLabel("走势类型")
        mg.addWidget(self.lbl_m_trend, 0, 2)
        self.cb_m_trend = QComboBox()
        mg.addWidget(self.cb_m_trend, 0, 3)
        self.lbl_m_rr = QLabel("盈亏比")
        mg.addWidget(self.lbl_m_rr, 0, 4)
        self.cb_m_rr = QComboBox()
        self.cb_m_rr.setEditable(True)
        mg.addWidget(self.cb_m_rr, 0, 5)
        self.lbl_m_wr = QLabel("胜率%")
        mg.addWidget(self.lbl_m_wr, 0, 6)
        self.cb_m_wr = QComboBox()
        self.cb_m_wr.setEditable(True)
        mg.addWidget(self.cb_m_wr, 0, 7)
        self.lbl_m_risk = QLabel("风险")
        mg.addWidget(self.lbl_m_risk, 1, 0)
        self.cb_m_risk = QComboBox()
        mg.addWidget(self.cb_m_risk, 1, 1, 1, 5)
        self.btn_meta_ok = QPushButton("确认买入")
        self.btn_meta_cancel = QPushButton("取消")
        mg.addWidget(self.btn_meta_ok, 1, 6)
        mg.addWidget(self.btn_meta_cancel, 1, 7)
        self.meta_bar.hide()
        lv.addWidget(self.meta_bar)

        # 条件单条
        self.order_bar = QWidget()
        oh = QHBoxLayout(self.order_bar)
        oh.setContentsMargins(0, 0, 0, 0)
        oh.addWidget(QLabel("条件单"))
        self.cb_order_type = QComboBox()
        self.cb_order_type.addItem("突破买入", "breakout")
        self.cb_order_type.addItem("回调买入", "pullback")
        oh.addWidget(self.cb_order_type)
        self.btn_order_minus = QPushButton("-")
        self.lbl_order_val = QLabel("—")
        self.btn_order_plus = QPushButton("+")
        oh.addWidget(self.btn_order_minus)
        oh.addWidget(self.lbl_order_val)
        oh.addWidget(self.btn_order_plus)
        self.btn_order_ok = QPushButton("挂单")
        self.btn_order_drop = QPushButton("撤单")
        self.btn_order_cancel = QPushButton("取消")
        oh.addWidget(self.btn_order_ok)
        oh.addWidget(self.btn_order_drop)
        oh.addWidget(self.btn_order_cancel)
        oh.addStretch(1)
        for btn in (self.btn_order_minus, self.btn_order_plus):
            btn.setAutoRepeat(True)
            btn.setAutoRepeatDelay(380)
            btn.setAutoRepeatInterval(90)
            btn.setMaximumWidth(34)
        self.order_bar.hide()
        lv.addWidget(self.order_bar)

        split.addWidget(left)

        # 右侧
        right_body = QWidget()
        rv = QVBoxLayout(right_body)
        rv.setContentsMargins(4, 0, 4, 0)
        rv.setSpacing(6)

        grp_stats = QGroupBox("本局统计")
        sg = QGridLayout(grp_stats)
        sg.setHorizontalSpacing(6)
        sg.setVerticalSpacing(2)
        self.stat_vals = {}
        for i, (key, cap) in enumerate((("equity", "当前资金"),
                                        ("ret", "收益率"),
                                        ("profit", "收益额"),
                                        ("winrate", "建仓胜率"),
                                        ("closed", "已平仓"),
                                        ("trades", "操作次数"),
                                        ("state", "当前状态"),
                                        ("base", "本局本金"))):
            self.stat_vals[key] = self._stat_cell(sg, i // 4, i % 4, cap)
        rv.addWidget(grp_stats)

        grp_hist = QGroupBox("训练历史（每一笔建仓）")
        hv = QVBoxLayout(grp_hist)
        self.lbl_overall = QLabel("")
        self.lbl_overall.setWordWrap(True)
        hv.addWidget(self.lbl_overall)
        self.tbl_hist = QTableWidget(0, 6)
        self.tbl_hist.setHorizontalHeaderLabels(
            ["标识码", "名称", "买入", "卖出", "盈亏", "收益率"])
        self.tbl_hist.verticalHeader().setVisible(False)
        self.tbl_hist.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tbl_hist.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tbl_hist.setSelectionMode(QAbstractItemView.SingleSelection)
        hh = self.tbl_hist.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(1, QHeaderView.Stretch)
        for c in (2, 3, 4, 5):
            hh.setSectionResizeMode(c, QHeaderView.ResizeToContents)
        self.tbl_hist.setMinimumHeight(150)
        hv.addWidget(self.tbl_hist, 1)
        pager = QHBoxLayout()
        self.btn_page_prev = QPushButton("上一页")
        self.lbl_page = QLabel("1 / 1")
        self.btn_page_next = QPushButton("下一页")
        pager.addWidget(self.btn_page_prev)
        pager.addWidget(self.lbl_page)
        pager.addWidget(self.btn_page_next)
        pager.addStretch(1)
        hv.addLayout(pager)
        nav = QHBoxLayout()
        self.btn_round_prev = QPushButton("回放上一条")
        self.btn_round_next = QPushButton("回放下一条")
        self.btn_back_session = QPushButton("回本局")
        nav.addWidget(self.btn_round_prev)
        nav.addWidget(self.btn_round_next)
        nav.addWidget(self.btn_back_session)
        nav.addStretch(1)
        hv.addLayout(nav)
        self.btn_back_session.hide()
        rv.addWidget(grp_hist, 1)

        grp_curve = QGroupBox("资金曲线（按笔）")
        cv = QVBoxLayout(grp_curve)
        self.cb_curve = QComboBox()
        cv.addWidget(self.cb_curve)
        self.curve = EquityCurve()
        cv.addWidget(self.curve)
        self.lbl_curve = QLabel("")
        self.lbl_curve.setWordWrap(True)
        cv.addWidget(self.lbl_curve)
        rv.addWidget(grp_curve)

        # 右栏内容较多，窗口变小时改为竖向滚动，避免底部被截断
        right = QScrollArea()
        right.setWidget(right_body)
        right.setWidgetResizable(True)
        right.setFrameShape(QFrame.NoFrame)
        right.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        right.setMinimumWidth(340)
        split.addWidget(right)
        split.setSizes([860, 400])
        split.setCollapsible(0, False)
        split.setCollapsible(1, False)
        split.setStretchFactor(0, 1)
        split.setStretchFactor(1, 0)
        root.addWidget(split, 1)

        self.lbl_status = QLabel("")
        self.lbl_status.setWordWrap(True)
        root.addWidget(self.lbl_status)

        # 信号
        self.btn_start.clicked.connect(self.on_start)
        self.btn_end.clicked.connect(self._end_session)
        self.btn_reset.clicked.connect(self._reset_capital)
        self.btn_meta_opts.clicked.connect(self._open_meta_opts)
        self.btn_buy.clicked.connect(lambda: self._open_meta("buy"))
        self.btn_sell.clicked.connect(self._on_sell)
        self.btn_order.clicked.connect(self._open_order_edit)
        self.btn_next.clicked.connect(self.on_next)
        self.btn_trail.clicked.connect(self._open_trail_edit)
        self.btn_take_minus.clicked.connect(lambda: self._adjust_level("take", -1))
        self.btn_take_plus.clicked.connect(lambda: self._adjust_level("take", 1))
        self.btn_stop_minus.clicked.connect(lambda: self._adjust_level("stop", -1))
        self.btn_stop_plus.clicked.connect(lambda: self._adjust_level("stop", 1))
        self.btn_level_ok.clicked.connect(self._confirm_levels)
        self.btn_level_cancel.clicked.connect(self._cancel_level_edit)
        self.btn_meta_ok.clicked.connect(self._confirm_meta)
        self.btn_meta_cancel.clicked.connect(self._close_meta)
        self.cb_order_type.currentIndexChanged.connect(self._on_order_type_changed)
        self.btn_order_minus.clicked.connect(lambda: self._adjust_order(-1))
        self.btn_order_plus.clicked.connect(lambda: self._adjust_order(1))
        self.btn_order_ok.clicked.connect(self._confirm_order)
        self.btn_order_drop.clicked.connect(self._drop_order)
        self.btn_order_cancel.clicked.connect(self._cancel_order_edit)
        self.cb_overlay.currentIndexChanged.connect(self._on_overlay_changed)
        self.btn_page_prev.clicked.connect(lambda: self._turn_page(-1))
        self.btn_page_next.clicked.connect(lambda: self._turn_page(1))
        self.tbl_hist.cellDoubleClicked.connect(self._on_hist_double_click)
        self.btn_round_prev.clicked.connect(lambda: self._nav_round(-1))
        self.btn_round_next.clicked.connect(lambda: self._nav_round(1))
        self.btn_back_session.clicked.connect(self._back_to_session)
        self.btn_note_save.clicked.connect(self._save_round_note)
        self.cb_curve.currentIndexChanged.connect(self._on_curve_changed)

        self._update_actions()
        self._update_hud()

    def _stat_cell(self, grid: QGridLayout, row: int, col: int,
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

    def _toggle_config(self, on: bool):
        self.grp_cfg.setVisible(on)
        self.btn_toggle_cfg.setText("收起配置" if on else "展开配置")

    def _sync_pool_enabled(self):
        mode = self.cb_pool.currentData()
        self.ed_codes.setEnabled(mode == "custom")
        for w in (self.chk_st, self.chk_kc, self.chk_cy, self.chk_bj):
            w.setEnabled(mode == "all")

    def _style_chart(self):
        bg = str(self.settings.value("chart_bg", "#0f1115"))
        self.chart.set_bg(bg)
        self.curve.set_bg(bg)
        up = self.settings.value("chart_up")
        down = self.settings.value("chart_down")
        if up and down:
            self.chart.set_updown_colors(str(up), str(down))
        try:
            periods = json.loads(self.settings.value("ma_periods", "[]") or "[]")
            colors = json.loads(self.settings.value("ma_colors", "[]") or "[]")
            width = float(self.settings.value("ma_width", 1.2))
        except (TypeError, ValueError, json.JSONDecodeError):
            periods, colors, width = [], [], 1.2
        self.chart.set_ma_config(periods or [5, 10, 20, 30],
                                 colors or None, width)

    # ---------------- 配置 ----------------
    def _collect_config(self) -> dict:
        mode = self.cb_pool.currentData()
        cfg = {"pre_bars": self.sp_pre.value(),
               "forward_days": self.sp_fwd.value(),
               "base": float(self.sp_base.value()),
               "date_start": self.de_start.date().toString("yyyy-MM-dd"),
               "date_end": self.de_end.date().toString("yyyy-MM-dd")}
        if mode == "custom":
            codes = [c.strip() for c in self.ed_codes.text().split(",")]
            cfg["pool"] = {"mode": "custom",
                           "codes": [c for c in codes
                                     if c.isdigit() and len(c) == 6]}
        else:
            cfg["pool"] = {"mode": mode,
                           "exclude": {"st": self.chk_st.isChecked(),
                                       "star": self.chk_kc.isChecked(),
                                       "chinext": self.chk_cy.isChecked(),
                                       "bse": self.chk_bj.isChecked()}}
        return cfg

    def _save_config(self):
        self.settings.setValue("train_config",
                               json.dumps(self._collect_config(),
                                          ensure_ascii=False))

    def _apply_saved_config(self):
        try:
            cfg = json.loads(self.settings.value("train_config", "") or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            return
        if not isinstance(cfg, dict):
            return
        pool = cfg.get("pool") or {}
        mode = pool.get("mode")
        idx = self.cb_pool.findData(mode)
        if idx >= 0:
            self.cb_pool.setCurrentIndex(idx)
        if mode == "custom":
            self.ed_codes.setText(",".join(pool.get("codes") or []))
        for key, chk in (("st", self.chk_st), ("star", self.chk_kc),
                         ("chinext", self.chk_cy), ("bse", self.chk_bj)):
            if key in (pool.get("exclude") or {}):
                chk.setChecked(bool(pool["exclude"][key]))
        for key, ed in (("date_start", self.de_start), ("date_end", self.de_end)):
            v = str(cfg.get(key) or "")
            if len(v) == 10:
                d = QDate.fromString(v, "yyyy-MM-dd")
                if d.isValid():
                    ed.setDate(d)
        for key, sp in (("pre_bars", self.sp_pre), ("forward_days", self.sp_fwd)):
            try:
                sp.setValue(int(cfg.get(key) or sp.value()))
            except (TypeError, ValueError):
                pass
        try:
            base = float(cfg.get("base") or 0)
        except (TypeError, ValueError):
            base = 0
        if base >= 1000:
            self.sp_base.setValue(base)

    # ---------------- 建仓记录候选 ----------------
    def _fill_meta_options(self, raw: dict | None = None):
        raw = raw if raw is not None else _read_raw()
        user = _meta_user_opts(raw)
        hist = _meta_options(raw)
        # 信号K / 走势类型 / 风险：只能从用户设置的候选里选，不可手填
        sel_pairs = ((self.cb_m_type, "type"), (self.cb_m_trend, "trend"),
                     (self.cb_m_risk, "risk"))
        for cb, key in sel_pairs:
            cur = cb.currentText().strip()
            items = user.get(key) or DEFAULT_META[key]
            cb.blockSignals(True)
            cb.clear()
            cb.addItem("请选择", "")
            for v in items:
                cb.addItem(v, v)  # data=文本，占位项 data=""，便于校验
            idx = cb.findText(cur) if cur else -1
            cb.setCurrentIndex(idx if idx >= 0 else 0)
            cb.blockSignals(False)
        # 盈亏比 / 胜率：仍可手填，候选来自历史最常用
        free_pairs = ((self.cb_m_rr, "rr"), (self.cb_m_wr, "winrate"))
        for cb, key in free_pairs:
            cur = cb.currentText().strip()
            items = hist.get(key) or DEFAULT_META[key]
            cb.blockSignals(True)
            cb.clear()
            cb.addItems(items[:8])
            cb.setCurrentIndex(-1)
            if cur:
                cb.setEditText(cur)
            cb.blockSignals(False)

    def _apply_meta_req(self, raw: dict | None = None):
        """按设置隐藏不必填的项，布局会自动收拢。"""
        self._meta_req = _meta_req(raw if raw is not None else _read_raw())
        pairs = ((self.lbl_m_type, self.cb_m_type, "type"),
                 (self.lbl_m_trend, self.cb_m_trend, "trend"),
                 (self.lbl_m_rr, self.cb_m_rr, "rr"),
                 (self.lbl_m_wr, self.cb_m_wr, "winrate"),
                 (self.lbl_m_risk, self.cb_m_risk, "risk"))
        shown = 0
        for lbl, w, key in pairs:
            need = bool(self._meta_req.get(key, True))
            lbl.setText(META_CAPS[key] + ("*" if need else ""))
            lbl.setVisible(need)
            w.setVisible(need)
            if need:
                shown += 1
        if shown == len(META_KEYS):
            self.meta_bar.setTitle("建仓记录（全部必填）")
        elif shown == 0:
            self.meta_bar.setTitle("建仓记录（无需填写）")
        else:
            self.meta_bar.setTitle("建仓记录（* 为必填）")

    def _open_meta_opts(self):
        raw = _read_raw()
        user = _meta_user_opts(raw)
        dlg = MetaOptsDialog(self, user, _meta_req(raw))
        if dlg.exec() != QDialog.Accepted:
            return
        _save_meta_user_opts(dlg.get_values())
        _save_meta_req(dlg.get_required())
        self._fill_meta_options()
        self._apply_meta_req()
        self._status("已更新建仓设置")

    # ---------------- 历史 / 统计 ----------------
    def reload_history(self):
        raw = _read_raw()
        sessions = sorted(raw.get("sessions") or [],
                          key=lambda s: s.get("created") or 0, reverse=True)
        rounds = []
        for s in sessions:
            try:
                rounds.extend(_rounds(s))
            except Exception:  # noqa: BLE001
                continue
        rounds.sort(key=lambda r: r.get("created") or 0, reverse=True)
        self.rounds = rounds
        cap = raw.get("capital")
        if cap is None:
            ended = [s for s in sessions if s.get("status") == "ended"]
            cap = _stats(ended[0])["equity"] if ended else TRAIN_BASE_DEFAULT
        self.capital = float(cap)
        self.lbl_capital.setText(_fmt_capital(self.capital))
        self._render_history()
        self._render_account()
        self._rebuild_curve_combo(sessions)
        self._render_curve(raw)
        self._fill_meta_options(raw)
        self._update_actions()

    def _render_history(self):
        items = self.rounds
        pages = max(1, math.ceil(len(items) / TRAIN_HIST_PAGE))
        page = min(max(1, self._hist_page), pages)
        self._hist_page = page
        self.lbl_page.setText(f"{page} / {pages}")
        self.btn_page_prev.setEnabled(page > 1)
        self.btn_page_next.setEnabled(page < pages)
        self.tbl_hist.setRowCount(0)
        start = (page - 1) * TRAIN_HIST_PAGE
        for r in items[start:start + TRAIN_HIST_PAGE]:
            row = self.tbl_hist.rowCount()
            self.tbl_hist.insertRow(row)
            holding = r["status"] == "holding"
            name = (f"{r.get('name') or ''} {r.get('code') or ''}".strip()
                    or "未揭晓")
            if r.get("note"):
                name += " · 有笔记"
            buy = f"{r['buy_date']} @{r['buy_price']}"
            sell = "持仓中" if holding else f"{r['sell_date']} @{r['sell_price']}"
            cells = [r["id"], name, buy, sell, _fmt_money(r["pnl"]),
                     _fmt_pct(r["ret"])]
            for c, text in enumerate(cells):
                item = QTableWidgetItem(str(text))
                if c == 0:
                    item.setData(Qt.UserRole, r["id"])
                if c == 4:
                    item.setForeground(QColor("#e2575f" if (r["pnl"] or 0) >= 0
                                              else "#2fa88a"))
                if c == 5:
                    item.setForeground(QColor("#e2575f" if (r["ret"] or 0) >= 0
                                              else "#2fa88a"))
                self.tbl_hist.setItem(row, c, item)
        if not items:
            self.lbl_overall.setText("还没有建仓记录，配置好参数后点「开始训练」。")
            return
        closed = [r for r in items if r["status"] != "holding"]
        wins = sum(1 for r in closed if (r["pnl"] or 0) > 0)
        pnl = sum(r["pnl"] or 0 for r in items)
        winrate = wins / len(closed) * 100 if closed else 0.0
        avg_ret = sum(r["ret"] or 0 for r in items) / len(items)
        sessions = len({r["session_id"] for r in items})
        self.lbl_overall.setText(
            f"共 {sessions} 局 · {len(items)} 笔 · 已平 {len(closed)} 笔 · "
            f"胜率 {winrate:.1f}% · 累计盈亏 {_fmt_money(pnl)} · "
            f"平均每笔 {_fmt_pct(avg_ret)}")

    def _render_account(self):
        if self.active and self.session:
            st = _stats(self.session)
            self.lbl_capital.setToolTip(
                f"进行中 {self.session['id']} · 当前 {_fmt_capital(st['equity'])}，"
                "结束后自动结转到下一局")
        elif self.session and self.session.get("status") == "ended":
            self.lbl_capital.setToolTip(
                f"{self.session['id']} 已结束："
                f"{self.session.get('name') or ''} {self.session.get('code') or ''}")
        else:
            self.lbl_capital.setToolTip("每局结算后的总资金会自动结转到下一局")

    def _rebuild_curve_combo(self, sessions: list):
        self.cb_curve.blockSignals(True)
        self.cb_curve.clear()
        self.cb_curve.addItem("全部交易 · 账户总资金", "account")
        for s in sessions:
            tag = ("进行中" if s.get("status") != "ended"
                   else (f"{s.get('name') or ''} {s.get('code') or ''}".strip()
                         or "已结束"))
            st = _stats(s)
            self.cb_curve.addItem(
                f"{s['id']} {s.get('start_date') or ''} {tag} "
                f"{_fmt_pct(st['return'])}", s["id"])
        idx = self.cb_curve.findData(self._curve_mode)
        if idx < 0:
            idx = 0
            self._curve_mode = "account"
        self.cb_curve.setCurrentIndex(idx)
        self.cb_curve.blockSignals(False)

    def _render_curve(self, raw: dict | None = None):
        raw = raw if raw is not None else _read_raw()
        if self._curve_mode == "account":
            curve = _account_curve(raw)
            desc = f"全部 {len(raw.get('sessions') or [])} 局 · 共 {curve['trades']} 笔交易，按训练顺序累计"
        else:
            s = next((x for x in raw.get("sessions") or []
                      if x.get("id") == self._curve_mode), None)
            if s is None:
                curve = {"base": 0, "values": [], "dates": [], "trades": 0}
                desc = ""
            else:
                curve = _equity_curve(s)
                desc = (f"本局 {curve['trades']} 笔交易"
                        + ("（进行中，含浮动盈亏）"
                           if s.get("status") != "ended" else ""))
        self.curve.set_data(curve["values"], curve["base"])
        vals = curve["values"]
        peak = max(vals) if vals else 0
        mdd = 0.0
        mx = -1e18
        for v in vals:
            mx = max(mx, v)
            if mx > 0:
                mdd = max(mdd, (mx - v) / mx * 100)
        info = f"{desc}"
        if vals:
            info += (f" · 期初 {_fmt_capital(vals[0])} · 最新 {_fmt_capital(vals[-1])}"
                     f" · 最高 {_fmt_capital(peak)} · 最大回撤 {mdd:.1f}%")
        self.lbl_curve.setText(info)

    def _on_curve_changed(self, _i: int):
        data_id = self.cb_curve.currentData()
        self._curve_mode = data_id or "account"
        self._render_curve()

    def _turn_page(self, delta: int):
        pages = max(1, math.ceil(len(self.rounds) / TRAIN_HIST_PAGE))
        self._hist_page = min(max(1, self._hist_page + delta), pages)
        self._render_history()

    def _on_hist_double_click(self, row: int, _col: int):
        item = self.tbl_hist.item(row, 0)
        if item is None:
            return
        rid = item.data(Qt.UserRole) or item.text()
        self._open_round(rid)

    # ---------------- 会话 ----------------
    def _maybe_resume(self):
        raw = _read_raw()
        active = max((s for s in raw.get("sessions") or []
                      if s.get("status") != "ended"),
                     key=lambda s: s.get("created") or 0, default=None)
        if active is None:
            return
        ret = QMessageBox.question(
            self, "继续训练",
            f"有未结束的训练 {active['id']}（起点 {active.get('start_date')}），"
            "是否继续？")
        if ret == QMessageBox.Yes:
            self._open_session(active)

    def on_start(self):
        if self._start_thread is not None and self._start_thread.isRunning():
            return
        cfg = self._collect_config()
        if cfg["date_end"] < cfg["date_start"]:
            self._status("结束日期不能早于开始日期")
            return
        pool = cfg["pool"]
        if pool.get("mode") == "custom" and not pool.get("codes"):
            self._status("请填写自定义股票代码（6 位数字，逗号分隔）")
            return
        if self.chk_save_cfg.isChecked():
            self._save_config()
        self.btn_start.setEnabled(False)
        self._status("正在抽取样本…")
        mas = [5, 10, 20, 30]
        self._start_thread = SampleThread(
            pool, cfg["date_start"], cfg["date_end"], cfg["pre_bars"],
            cfg["forward_days"], mas, self)
        self._start_thread.ok.connect(self._on_sample_ok)
        self._start_thread.failed.connect(self._on_sample_failed)
        self._start_thread.finished.connect(self._on_sample_finished)
        self._start_thread.start()

    def _on_sample_finished(self):
        self.btn_start.setEnabled(True)
        self._start_thread = None

    def _on_sample_failed(self, msg: str):
        self._status(f"选取样本失败：{msg}")

    def _on_sample_ok(self, sample: dict):
        chart = sample.get("chart") or {}
        stock = sample.get("stock") or {}
        raw = _read_raw()
        base = float(raw.get("capital") or self.sp_base.value()
                     or TRAIN_BASE_DEFAULT)
        sid = _new_id(raw)
        session = {
            "id": sid, "created": time.time(),
            "code": stock.get("code") or chart.get("code") or "",
            "name": stock.get("name") or chart.get("name") or "",
            "start_date": chart.get("match_date") or "",
            "pre_bars": self.sp_pre.value(),
            "forward_days": self.sp_fwd.value(),
            "base": base, "status": "active", "trades": [], "chart": chart,
        }
        raw.setdefault("sessions", []).append(session)
        if len(raw["sessions"]) > TRAIN_MAX_SESSIONS:
            raw["sessions"] = raw["sessions"][-TRAIN_MAX_SESSIONS:]
        _write_raw(raw)
        self._status("")
        self._open_session(session)
        self.reload_history()

    def _open_session(self, session: dict):
        """载入一局训练：图表脱敏，揭示停在起点。"""
        self.session = session
        self.chart_data = session.get("chart") or {}
        self.active = session.get("status") != "ended"
        self.replaying = False
        self.replay_id = ""
        self.note_bar.hide()
        self.ed_round_note.clear()
        self.btn_back_session.hide()
        self._close_level_edit()
        self._close_meta()
        self._close_order_edit()
        chart = self.chart_data
        dates = chart.get("dates") or []
        reveal = int(chart.get("reveal_end") or chart.get("match_idx") or 0)
        if not self.active:
            reveal = max(0, len(dates) - 1)
        self._load_chart(reveal)
        od = session.get("order")
        self.chart.set_order({"price": float(od["price"]), "type": od.get("type")}
                             if od else None)
        self.btn_end.setText("结束并揭晓" if self.active else "本局战绩")
        self._update_actions()
        self._update_hud()
        if not self.active:
            self._status(f"{session['id']} 已结束："
                         f"{session.get('name') or ''} {session.get('code') or ''}")

    def _load_chart(self, reveal: int, match_date: str = ""):
        chart = self.chart_data or {}
        dates = chart.get("dates") or []
        if not dates:
            return
        cols = {"date": dates}
        for key in ("open", "high", "low", "close", "volume", "pct", "turnover"):
            if chart.get(key):
                cols[key] = chart[key]
        df = pd.DataFrame(cols)
        for key in list(chart.keys()):
            if (key.startswith("ma") and key[2:].isdigit()
                    and chart.get(key)):
                df[key] = chart[key]
        code = "" if self.active else (self.session or {}).get("code", "")
        name = "双盲训练" if self.active else ((self.session or {}).get("name")
                                              or "训练复盘")
        self.chart.set_data(code, name, df,
                            match_date or chart.get("match_date") or dates[0])
        self.chart.set_reveal(reveal)
        self.chart.set_markers(self._markers_now())
        self.chart.fit_all()

    def _markers_now(self) -> list:
        chart = self.chart_data or {}
        dates = chart.get("dates") or []
        out = []
        for t in (self.session or {}).get("trades") or []:
            d = t.get("date")
            if d in dates:
                out.append({"idx": dates.index(d), "price": t.get("price"),
                            "type": t.get("action")})
        return out

    def _load_session(self):
        if not self.session:
            return None, None
        raw = _read_raw()
        sid = self.session.get("id")
        for s in raw.get("sessions") or []:
            if s.get("id") == sid:
                return raw, s
        return raw, None

    def _commit(self, raw: dict, session: dict):
        if session is not None:
            _write_raw(raw)
            self.session = session
            self.chart_data = session.get("chart") or {}
            self.chart.set_markers(self._markers_now())

    # ---------------- 买卖 ----------------
    def _on_sell(self):
        self._do_trade("sell")

    def _do_trade(self, action: str, meta: dict | None = None):
        if not self.active or not self.chart_data:
            return
        date = self.chart.current_reveal_date()
        if not date:
            return
        raw, s = self._load_session()
        if s is None:
            self._status("训练记录不存在")
            return
        chart = s.get("chart") or {}
        dates = chart.get("dates") or []
        idx = dates.index(date) if date in dates else -1
        if idx < 0:
            return
        price = chart["close"][idx]
        if price is None or price <= 0:
            self._status("取不到当日收盘价")
            return
        holding = _stats(s).get("holding")
        if action == "buy" and holding:
            self._status("已持仓，请先卖出")
            return
        if action == "sell" and not holding:
            self._status("当前空仓，无法卖出")
            return
        if action == "sell":
            # T+1：买入当天不能卖出（含条件单成交当日）
            op = _stats(s).get("open_position")
            if op and op.get("date") == date:
                self._status("买入当天不能卖出，请下一日再操作")
                return
        trades = s.setdefault("trades", [])
        n = len([t for t in trades if t.get("action") == action]) + 1
        trade = {"id": f"{s['id']}-{action.upper()}{n:02d}",
                 "action": action, "date": date, "price": float(price),
                 "ts": time.time()}
        if action == "buy":
            clean = _meta_clean(meta)
            if clean:
                trade["meta"] = clean
        trades.append(trade)
        chart["reveal_end"] = max(int(chart.get("reveal_end") or 0), idx)
        if action == "buy":
            s.pop("order", None)
            self.chart.set_order(None)
            self.order_editing = False
            self.order_bar.hide()
        self._commit(raw, s)
        self._update_hud()
        if action == "buy":
            self._close_meta()
            self._start_level_edit(trade)
        else:
            self.chart.set_levels(None)
            self._close_level_edit()
            self._status(f"已卖出 @ {trade['price']:.2f}（{date}）")
        self.reload_history()

    # ---------------- 建仓记录表单 ----------------
    def _open_meta(self, mode: str):
        if not self.active:
            return
        if self.need_levels or self.level_editing:
            self._status("请先完成止盈止损设置")
            return
        if mode == "order" and not self.order_editing:
            return
        self.meta_mode = mode
        self.meta_editing = True
        d = self.meta_draft or {}
        self.cb_m_type.setCurrentText(d.get("type") or "")
        self.cb_m_trend.setCurrentText(d.get("trend") or "")
        self.cb_m_rr.setEditText(d.get("rr") or "")
        self.cb_m_wr.setEditText(d.get("wr") or "")
        self.cb_m_risk.setCurrentText(d.get("risk") or "")
        self.btn_meta_ok.setText("挂单" if mode == "order" else "确认买入")
        self.meta_bar.show()
        for key, w in (("type", self.cb_m_type), ("trend", self.cb_m_trend),
                       ("rr", self.cb_m_rr), ("winrate", self.cb_m_wr),
                       ("risk", self.cb_m_risk)):
            if self._meta_req.get(key, True):
                w.setFocus()
                break
        self._update_actions()

    def _close_meta(self):
        self.meta_editing = False
        self.meta_mode = ""
        self.meta_bar.hide()
        self._update_actions()

    def _read_meta(self):
        req = self._meta_req
        out: dict = {}
        draft: dict = {}
        if req.get("type"):
            v = str(self.cb_m_type.currentData() or "").strip()
            if not v:
                self._status("请先选择信号K")
                return None
            out["type"] = draft["type"] = v
        if req.get("trend"):
            v = str(self.cb_m_trend.currentData() or "").strip()
            if not v:
                self._status("请先选择走势类型")
                return None
            out["trend"] = draft["trend"] = v
        if req.get("rr"):
            try:
                rr = float(self.cb_m_rr.currentText().strip())
            except (TypeError, ValueError):
                rr = 0.0
            if rr <= 0:
                self._status("请填写盈亏比，例如 3")
                return None
            out["rr"] = rr
            draft["rr"] = f"{rr:g}"
        if req.get("winrate"):
            try:
                wr = float(self.cb_m_wr.currentText().strip())
            except (TypeError, ValueError):
                wr = -1.0
            if not (0 <= wr <= 100):
                self._status("请填写胜率 0-100")
                return None
            out["winrate"] = wr
            draft["wr"] = f"{wr:g}"
        if req.get("risk"):
            v = str(self.cb_m_risk.currentData() or "").strip()
            if not v:
                self._status("请先选择风险")
                return None
            out["risk"] = draft["risk"] = v
        self.meta_draft = draft
        return out

    def _confirm_meta(self):
        if not self.meta_editing:
            return
        if self.meta_mode == "order" and not self.order_editing:
            self._close_meta()
            return
        meta = self._read_meta()
        if meta is None:
            return
        self.btn_meta_ok.setEnabled(False)
        try:
            if self.meta_mode == "order":
                self._place_order(meta)
            else:
                self._do_trade("buy", meta)
        finally:
            self.btn_meta_ok.setEnabled(True)

    # ---------------- 止盈止损 ----------------
    def _start_level_edit(self, trade: dict, note: str = ""):
        if not trade:
            return
        price = float(trade.get("price") or 0)
        if price <= 0:
            return
        self.need_levels = True
        self.level_editing = True
        self.level_mode = "new"
        self.pending_trade = trade
        self.btn_take_minus.setEnabled(True)
        self.btn_stop_minus.setEnabled(True)
        self.btn_level_cancel.hide()
        self.chart.set_levels({"buy": price,
                               "take": round(price * 1.1, 2),
                               "stop": round(price * 0.95, 2)})
        self.level_bar.show()
        self._update_level_labels()
        self._status((note + "；" if note else "")
                     + "请先设置止盈止损，确认后才能点「下一日」")
        self._update_actions()

    def _open_trail_edit(self):
        if not self.active or not self.session:
            return
        buy = next((t for t in reversed((self.session.get("trades") or []))
                    if t.get("action") == "buy"), None)
        if not buy or buy.get("take_profit") is None:
            return
        if not _stats(self.session).get("holding"):
            self._status("当前空仓，无需调整")
            return
        self.pending_trade = buy
        self.level_mode = "trail"
        self.level_editing = True
        self.need_levels = False
        self.btn_take_minus.setEnabled(False)
        self.btn_stop_minus.setEnabled(False)
        self.btn_level_cancel.show()
        self.chart.set_levels({"buy": float(buy["price"]),
                               "take": float(buy["take_profit"]),
                               "stop": float(buy["stop_loss"])})
        self.level_bar.show()
        self._update_level_labels()
        self._status("只能上移，不能下移")
        self._update_actions()

    def _close_level_edit(self):
        self.level_editing = False
        self.need_levels = False
        self.level_mode = ""
        self.pending_trade = None
        self.level_bar.hide()
        self.btn_level_cancel.hide()
        self.btn_take_minus.setEnabled(True)
        self.btn_stop_minus.setEnabled(True)
        self._update_actions()

    def _cancel_level_edit(self):
        tr = self.pending_trade
        if tr and tr.get("take_profit") is not None:
            self.chart.set_levels({"buy": float(tr["price"]),
                                   "take": float(tr["take_profit"]),
                                   "stop": float(tr["stop_loss"])})
        self._close_level_edit()

    def _update_level_labels(self):
        lv = self.chart.levels()
        if not lv:
            return
        self.lbl_take_val.setText(f"{float(lv['take']):.2f}")
        self.lbl_stop_val.setText(f"{float(lv['stop']):.2f}")

    def _adjust_level(self, which: str, direction: int):
        lv = self.chart.levels()
        if not lv or not self.level_editing:
            return
        trail = self.level_mode == "trail"
        if trail and direction < 0:
            return
        buy = float(lv.get("buy") or 0)
        # 每点一次按买入价的 0.2% 步进，避免一下跳动过大
        step = max(0.01, round(buy * 0.002, 2))
        cur = float(lv.get(which) or 0)
        nxt = round(cur + direction * step, 2)
        if which == "take":
            if not trail:
                nxt = max(round(buy * 1.005, 2), nxt)
            lv["take"] = nxt
        else:
            if not trail:
                nxt = min(round(buy * 0.995, 2), max(0.01, nxt))
            lv["stop"] = nxt
        self.chart.set_levels(lv)
        self._update_level_labels()

    def _confirm_levels(self):
        tr = self.pending_trade
        lv = self.chart.levels()
        if not tr or not lv or not self.session:
            return
        price = float(tr.get("price") or 0)
        take = float(lv.get("take") or 0)
        stop = float(lv.get("stop") or 0)
        trail = self.level_mode == "trail"
        if trail:
            old_take = tr.get("take_profit")
            old_stop = tr.get("stop_loss")
            if old_take is not None and take < float(old_take) - 1e-9:
                self._status("止盈位只能上移，不能下移")
                return
            if old_stop is not None and stop < float(old_stop) - 1e-9:
                self._status("止损位只能上移，不能下移")
                return
        else:
            if not take > price:
                self._status("止盈线必须在买入价上方")
                return
            if not stop < price:
                self._status("止损线必须在买入价下方")
                return
        if stop >= take:
            self._status("止损价必须低于止盈价")
            return
        raw, s = self._load_session()
        if s is None:
            return
        trade = next((t for t in s.get("trades") or []
                      if t.get("id") == tr.get("id")), None)
        if trade is None:
            return
        trade["take_profit"] = round(take, 2)
        trade["stop_loss"] = round(stop, 2)
        self._commit(raw, s)
        tr.update({"take_profit": trade["take_profit"],
                   "stop_loss": trade["stop_loss"]})
        self.chart.set_levels({"buy": float(trade["price"]),
                               "take": trade["take_profit"],
                               "stop": trade["stop_loss"]})
        self._close_level_edit()
        self._status(f"已设置止盈 {trade['take_profit']:.2f} "
                     f"止损 {trade['stop_loss']:.2f}")
        self.reload_history()

    # ---------------- 条件单 ----------------
    def _last_close(self):
        chart = self.chart_data or {}
        close = chart.get("close") or []
        idx = self.chart.reveal_index()
        if 0 <= idx < len(close):
            v = close[idx]
            return None if v is None else float(v)
        return None

    def _open_order_edit(self):
        if not self.active or not self.session:
            return
        if _stats(self.session).get("holding"):
            self._status("持仓中不能挂条件单")
            return
        last = self._last_close()
        if not last:
            self._status("暂无可用价格")
            return
        cur = self.session.get("order")
        self.order_type = (cur or {}).get("type") or "breakout"
        self.order_price = (float(cur["price"]) if cur
                            else round(last * (1.02 if self.order_type == "breakout"
                                               else 0.98), 2))
        self.order_editing = True
        self.cb_order_type.blockSignals(True)
        self.cb_order_type.setCurrentIndex(
            0 if self.order_type == "breakout" else 1)
        self.cb_order_type.blockSignals(False)
        self.order_bar.show()
        self.lbl_order_val.setText(f"{self.order_price:.2f}")
        self.chart.set_order({"price": self.order_price, "type": self.order_type})
        self._update_actions()

    def _on_order_type_changed(self, _i: int):
        if not self.order_editing:
            return
        self.order_type = self.cb_order_type.currentData() or "breakout"
        last = self._last_close() or 0.0
        if last:
            if self.order_type == "breakout" and self.order_price <= last:
                self.order_price = round(last * 1.02, 2)
            elif self.order_type == "pullback" and self.order_price >= last:
                self.order_price = round(last * 0.98, 2)
        self.lbl_order_val.setText(f"{self.order_price:.2f}")
        self.chart.set_order({"price": self.order_price, "type": self.order_type})

    def _adjust_order(self, direction: int):
        if not self.order_editing:
            return
        last = self._last_close() or 0.0
        step = max(0.01, round(last * 0.002, 2)) if last else 0.01
        price = round(self.order_price + direction * step, 2)
        if self.order_type == "breakout":
            price = max(round(last * 1.002, 2), price) if last else max(0.01, price)
        else:
            price = min(round(last * 0.998, 2), price) if last else max(0.01, price)
            price = max(0.01, price)
        self.order_price = price
        self.lbl_order_val.setText(f"{price:.2f}")
        self.chart.set_order({"price": price, "type": self.order_type})

    def _confirm_order(self):
        if not self.session or not self.order_editing:
            return
        self._open_meta("order")

    def _place_order(self, meta: dict | None):
        if not self.session or not self.active:
            return
        last = self._last_close()
        date = self.chart.current_reveal_date()
        price = round(float(self.order_price), 2)
        if price <= 0:
            self._status("触发价必须大于 0")
            return
        if last:
            tip = f"{last:.2f}（{date} 收盘）" if date else f"{last:.2f}"
            if self.order_type == "breakout" and price <= last + 1e-9:
                self._status(f"突破买入价需高于当前价 {tip}")
                return
            if self.order_type == "pullback" and price >= last - 1e-9:
                self._status(f"回调买入价需低于当前价 {tip}")
                return
        raw, s = self._load_session()
        if s is None:
            return
        order = {"type": self.order_type, "price": round(price, 3),
                 "ts": time.time()}
        clean = _meta_clean(meta)
        if clean:
            order["meta"] = clean
        s["order"] = order
        self._commit(raw, s)
        self._close_meta()
        self._close_order_edit()
        self.chart.set_order({"price": order["price"], "type": order["type"]})
        self._status(f"已挂条件单 "
                     f"{'突破' if order['type'] == 'breakout' else '回调'} "
                     f"{order['price']:.2f}")
        self._update_hud()

    def _drop_order(self):
        if not self.session:
            return
        raw, s = self._load_session()
        if s is None:
            return
        s.pop("order", None)
        self._commit(raw, s)
        self.chart.set_order(None)
        self._close_order_edit()
        self._status("已撤销条件单")
        self._update_hud()

    def _close_order_edit(self):
        self.order_editing = False
        self.order_bar.hide()
        if self.meta_editing and self.meta_mode == "order":
            self.meta_editing = False
            self.meta_mode = ""
            self.meta_bar.hide()
        if self.session:
            od = self.session.get("order")
            self.chart.set_order({"price": float(od["price"]),
                                  "type": od.get("type")}
                                 if od else None)
        self._update_actions()

    def _cancel_order_edit(self):
        self._close_order_edit()

    # ---------------- 下一日 ----------------
    def on_next(self):
        if not self.active:
            return
        if self.need_levels:
            self._status("请先设置止盈止损")
            return
        if self.level_editing:
            self._status("请先确认或取消止盈止损调整")
            return
        if self.meta_editing:
            self._status("请先选择信号K等信息")
            return
        if self.replaying:
            return
        if self.order_editing:
            self._close_order_edit()
        dates = (self.chart_data or {}).get("dates") or []
        old = self.chart.reveal_index()
        if old < 0 or old >= len(dates) - 1:
            self._end_session()
            return
        self.chart.next_day()
        new = self.chart.reveal_index()
        raw, s = self._load_session()
        if s is None:
            return
        sess_chart = s.get("chart") or {}
        sess_chart["reveal_end"] = max(int(sess_chart.get("reveal_end") or 0), new)
        executed = _auto_execute(s, old, new)
        bought = None
        if not executed:
            bought = _auto_buy(s, old, new)
        self._commit(raw, s)
        if executed:
            self._reveal_to_date(executed["date"])
            self.chart.set_levels(None)
            self._close_level_edit()
            self._update_hud()
            self.reload_history()
            kind = "止盈" if executed["kind"] == "take" else "止损"
            self._status(f"触及{kind} {executed['price']:.2f}，已自动卖出"
                         f"（{executed['date']}）")
        elif bought:
            self._reveal_to_date(bought["date"])
            self._close_level_edit()
            self._update_hud()
            self.reload_history()
            self._status(f"条件单成交 {bought['price']:.2f}"
                         f"（{bought['date']}），请设置止盈止损")
            buys = [t for t in s.get("trades") or [] if t.get("action") == "buy"]
            if buys:
                self._start_level_edit(
                    buys[-1], f"条件单成交 {bought['price']:.2f}"
                              f"（{bought['date']}）")
        else:
            self._update_hud()
            if self.chart_data:
                self.chart_data["reveal_end"] = new
        if new >= len(dates) - 1:
            self._end_session()

    def _reveal_to_date(self, date: str):
        dates = (self.chart_data or {}).get("dates") or []
        if date in dates:
            self.chart.set_reveal(dates.index(date))

    # ---------------- 结束 / 结算 ----------------
    def _end_session(self):
        if not self.session:
            return
        raw, s = self._load_session()
        if s is None:
            return
        settled = None
        if s.get("status") != "ended":
            # K线已到底：持仓按结束日收盘价结算
            settled = _settle_at_last_bar(s)
            s["settle_idx"] = int((s.get("chart") or {}).get("reveal_end") or 0)
            raw["capital"] = _stats(s)["equity"]
            s["status"] = "ended"
            s.pop("order", None)
            self._commit(raw, s)
            _flush_raw()   # 本局结束：同步落盘，避免进程异常退出丢数据
        self.active = False
        self.need_levels = False
        self._close_level_edit()
        self._close_meta()
        self._close_order_edit()
        dates = (self.chart_data or {}).get("dates") or []
        if dates:
            # 揭晓后显示真实代码/名称与全部K线
            self._load_chart(len(dates) - 1)
        self.chart.set_levels(None)
        self.chart.set_order(None)
        self.btn_end.setText("本局战绩")
        self._update_actions()
        self._update_hud()
        self.reload_history()
        if settled:
            self._status(f"K线已到底，按 {settled['date']} 收盘价 "
                         f"{settled['price']:.2f} 结算")
        self._show_result(s)

    def _show_result(self, session: dict):
        st = _stats(session)
        win = f"{st['winrate']:.1f}%" if st["closed"] else "—"
        dlg = QDialog(self)
        dlg.setWindowTitle("本局结束")
        v = QVBoxLayout(dlg)
        title = QLabel(f"{session.get('id') or ''} 本局结束")
        f = title.font()
        f.setBold(True)
        f.setPointSize(f.pointSize() + 2)
        title.setFont(f)
        v.addWidget(title)
        info = QLabel(
            f"当前资金 {_fmt_capital(st['equity'])}\n"
            f"收益率 {_fmt_pct(st['return'])}　收益额 {_fmt_money(st['profit'])}\n"
            f"建仓胜率 {win}　已平仓 {st['closed']} 笔　"
            f"操作次数 {st['trades']}\n"
            f"结束状态 {'持仓中' if st['holding'] else '空仓'}")
        v.addWidget(info)
        settle = next((t for t in session.get("trades") or []
                       if t.get("action") == "sell"
                       and t.get("auto") == "settle"), None)
        if settle:
            note_text = (f"K线已到底，按 {settle['date']} 收盘价 "
                         f"{float(settle['price']):.2f} 结算")
        else:
            note_text = (
                f"已揭晓：{session.get('name') or ''} {session.get('code') or ''}"
                if session.get("name") else "复盘可查看已揭晓的全部K线")
        note = QLabel(note_text)
        note.setStyleSheet("color:#8b93a3;")
        v.addWidget(note)
        btns = QHBoxLayout()
        b_review = QPushButton("复盘")
        b_end = QPushButton("结束")
        b_next = QPushButton("下一局")
        btns.addWidget(b_review)
        btns.addWidget(b_end)
        btns.addWidget(b_next)
        btns.addStretch(1)
        v.addLayout(btns)

        def review():
            dlg.accept()
            dates = (self.chart_data or {}).get("dates") or []
            if dates:
                self.chart.set_reveal(len(dates) - 1)
            self.chart.fit_all()
            self._status("已揭晓全部K线，可缩放复盘")

        def next_round():
            dlg.accept()
            self.on_start()

        b_review.clicked.connect(review)
        b_end.clicked.connect(dlg.accept)
        b_next.clicked.connect(next_round)
        dlg.exec()

    # ---------------- 账户 ----------------
    def _reset_capital(self):
        base = max(1000.0, float(self.sp_base.value() or TRAIN_BASE_DEFAULT))
        ret = QMessageBox.question(
            self, "重置资金",
            f"把账户总资金重置为 {_fmt_capital(base)}？\n"
            "历史记录保留，下一局从该本金开始。")
        if ret != QMessageBox.Yes:
            return
        raw = _read_raw()
        raw["capital"] = base
        _write_raw(raw)
        _flush_raw()
        self.reload_history()
        self._status(f"已重置，下一局从 {_fmt_capital(base)} 开始")

    # ---------------- 回放 ----------------
    def _open_round(self, rid: str):
        if not rid:
            return
        raw = _read_raw()
        sid = rid.split("-")[0]
        s = next((x for x in raw.get("sessions") or []
                  if x.get("id") == sid), None)
        if s is None:
            self._status("训练记录不存在")
            return
        try:
            pub = _round_public(s, rid)
        except KeyError as e:
            self._status(str(e))
            return
        self.replaying = True
        self.replay_id = rid
        self.replay_idx = next((i for i, r in enumerate(self.rounds)
                                if r["id"] == rid), -1)
        pub_chart = pub.get("chart") or {}
        self.chart_data = pub_chart
        row = pub.get("round") or {}
        self.replay_meta = row.get("meta") or {}
        self._load_chart(int(pub_chart.get("reveal_end") or 0),
                         str(row.get("buy_date") or ""))
        self.chart.set_markers(pub_chart.get("markers") or [])
        # 历史回放：用虚线标出该笔的买入 / 卖出价位
        lv: dict = {}
        if row.get("buy_price") is not None:
            lv["buy"] = row.get("buy_price")
        if row.get("sell_price") is not None:
            lv["sell"] = row.get("sell_price")
        self.chart.set_levels(lv or None)
        self.chart.set_order(None)
        self.chart.fit_all()
        self.ed_round_note.setPlainText(str(row.get("note") or ""))
        self.note_bar.show()
        if self.session and self.session.get("status") != "ended":
            self.btn_back_session.show()
        self._update_actions()
        tail = ("持仓中" if row.get("status") == "holding"
                else f"卖 {row.get('sell_date')} @{row.get('sell_price')}")
        self._status(f"回放 {rid} · 买 {row.get('buy_date')} "
                     f"@{row.get('buy_price')} · {tail}")
        self._update_hud()

    def _save_round_note(self):
        rid = self.replay_id
        if not self.replaying or not rid:
            return
        text = self.ed_round_note.toPlainText().strip()
        if len(text) > 2000:
            self._status("笔记最多 2000 字")
            return
        raw = _read_raw()
        for s in raw.get("sessions") or []:
            trade = next((t for t in s.get("trades") or []
                          if t.get("id") == rid and t.get("action") == "buy"), None)
            if trade is not None:
                trade["note"] = text
                _write_raw(raw)
                _flush_raw()   # 笔记是用户显式保存，立即落盘
                for row in self.rounds:
                    if row.get("id") == rid:
                        row["note"] = text
                self._render_history()
                self._status(f"已保存 {rid} 的复盘笔记" if text
                             else f"已清空 {rid} 的复盘笔记")
                return
        self._status("建仓记录不存在")

    def _nav_round(self, delta: int):
        if not self.rounds:
            return
        idx = self.replay_idx + delta
        idx = max(0, min(len(self.rounds) - 1, idx))
        self._open_round(self.rounds[idx]["id"])

    def _back_to_session(self):
        if not self.session:
            return
        self.replaying = False
        self.replay_id = ""
        self.note_bar.hide()
        self.btn_back_session.hide()
        chart = self.session.get("chart") or {}
        self.chart_data = chart
        dates = chart.get("dates") or []
        reveal = (len(dates) - 1 if self.session.get("status") == "ended"
                  else int(chart.get("reveal_end") or 0))
        self._load_chart(reveal)
        self.chart.set_levels(None)
        od = self.session.get("order")
        self.chart.set_order({"price": float(od["price"]),
                              "type": od.get("type")} if od else None)
        self._update_actions()
        self._update_hud()

    # ---------------- 叠加指数 ----------------
    def _on_overlay_changed(self, _idx: int):
        spec = self.cb_overlay.currentData()
        if not spec:
            self.chart.clear_overlay()
            return
        if not self.chart_data:
            self._status("请先开始训练")
            return
        if self._overlay_thread is not None and self._overlay_thread.isRunning():
            return
        code, name, secid = spec
        dates = self.chart_data.get("dates") or []
        beg = str(dates[0]).replace("-", "") if dates else "19900101"
        end = str(dates[-1]).replace("-", "") if dates else \
            datetime.now().strftime("%Y%m%d")
        self._status(f"加载 {name} 日K数据中…")
        self._overlay_thread = OverlayThread(code, name, secid, beg, end, self)
        self._overlay_thread.ok.connect(self._on_overlay_ok)
        self._overlay_thread.failed.connect(self._on_overlay_failed)
        self._overlay_thread.start()

    def _on_overlay_ok(self, payload: dict):
        self.chart.set_overlay(payload["code"], payload["name"],
                               payload["df"], "index")
        self._status(f"已叠加 {payload['name']} 日K（橙/蓝蜡烛）")

    def _on_overlay_failed(self, msg: str):
        self._status(f"叠加失败：{msg}")

    # ---------------- 状态 ----------------
    def _status(self, text: str):
        self.lbl_status.setText(text)

    def _update_actions(self):
        st = _stats(self.session) if self.session else None
        self.holding = bool(st and st.get("holding"))
        active = self.active and not self.replaying
        busy = self.meta_editing or self.level_editing
        self.btn_buy.setEnabled(active and not self.holding and not busy)
        op = st.get("open_position") if st else None
        cur_date = self.chart.current_reveal_date() if self.chart else None
        buy_today = bool(op and cur_date and op.get("date") == cur_date)
        self.btn_sell.setEnabled(active and self.holding and not busy
                                 and not buy_today)
        self.btn_sell.setToolTip(
            "买入当天不能卖出（T+1），请下一日再操作" if buy_today else "")
        self.btn_order.setEnabled(active and not self.holding and not busy
                                  and not self.order_editing)
        self.btn_next.setEnabled(active and not self.level_editing
                                 and not self.meta_editing)
        buy_trade = None
        if self.session:
            buy_trade = next((t for t in reversed(self.session.get("trades") or [])
                              if t.get("action") == "buy"), None)
        self.btn_trail.setVisible(
            active and self.holding and not self.level_editing
            and buy_trade is not None and buy_trade.get("take_profit") is not None)
        self.btn_end.setEnabled(bool(self.session) and not self.replaying)

    def _update_hud(self):
        # 历史回放：优先显示该笔五项摘要（回放时可能没有进行中的 session）
        if self.replaying:
            line = _meta_line(self.replay_meta)
            self.lbl_hud.setText(line if line else "回放中")
            self._update_stats_labels(_stats(self.session) if self.session else None)
            return
        if not self.session:
            self.lbl_hud.setText("配置好参数后点「开始训练」；买入前需填写建仓记录，"
                                 "买入后先设止盈止损")
            self._update_stats_labels(None)
            return
        st = _stats(self.session)
        self._update_stats_labels(st)
        parts = [f"资金 {_fmt_capital(st['equity'])}",
                 f"收益率 {_fmt_pct(st['return'])}",
                 f"收益额 {_fmt_money(st['profit'])}",
                 f"已平 {st['closed']} 笔",
                 f"胜率 {st['winrate']:.1f}%"]
        pos = st.get("open_position")
        if pos:
            buy = next((t for t in reversed(self.session.get("trades") or [])
                        if t.get("id") == pos["id"]), {})
            lv = (f"止盈 {buy['take_profit']:.2f} 止损 {buy['stop_loss']:.2f}"
                  if buy.get("take_profit") is not None else "未设止盈止损")
            parts.append(f"建仓 {pos['date']} @{pos['price']:.2f} {lv}")
            meta_txt = _meta_text(buy.get("meta"))
            if meta_txt:
                parts.append(meta_txt)
        elif st.get("holding"):
            parts.append("持仓中")
        else:
            od = self.session.get("order")
            if od:
                parts.append(f"条件单 "
                             f"{'突破' if od.get('type') == 'breakout' else '回调'} "
                             f"{float(od['price']):.2f}")
            else:
                parts.append("空仓")
        if self.session.get("status") == "ended":
            parts.append("已结束")
        self.lbl_hud.setText(" · ".join(parts))

    def _update_stats_labels(self, st: dict | None):
        if not st:
            for lb in self.stat_vals.values():
                lb.setText("—")
            self.stat_vals["state"].setText("—")
            return
        self.stat_vals["equity"].setText(_fmt_capital(st["equity"]))
        self.stat_vals["ret"].setText(_fmt_pct(st["return"]))
        self.stat_vals["profit"].setText(_fmt_money(st["profit"]))
        self.stat_vals["winrate"].setText(
            f"{st['winrate']:.1f}%" if st["closed"] else "—")
        self.stat_vals["closed"].setText(str(st["closed"]))
        self.stat_vals["trades"].setText(str(st["trades"]))
        self.stat_vals["state"].setText("持仓中" if st["holding"] else "空仓")
        self.stat_vals["base"].setText(_fmt_capital(st["base"]))

    # ---------------- 窗口尺寸 ----------------
    def _restore_geometry(self):
        """恢复上次尺寸；首次打开按屏幕可用区域取合适大小。"""
        geo = self.settings.value("train_geom")
        if geo is not None and self.restoreGeometry(geo):
            return
        scr = self.screen()
        if scr is None:
            self.resize(1320, 860)
            return
        avail = scr.availableGeometry()
        self.resize(min(1320, max(900, avail.width() - 60)),
                    min(860, max(520, avail.height() - 60)))

    def showEvent(self, e):
        super().showEvent(e)
        # 上次尺寸可能来自更大的显示器：超出屏幕时收进可用区域
        scr = self.screen()
        if scr is None:
            return
        avail = scr.availableGeometry()
        g = self.frameGeometry()
        if avail.contains(g):
            return
        w = min(g.width(), avail.width())
        h = min(g.height(), avail.height())
        x = min(max(g.x(), avail.x()), avail.x() + avail.width() - w)
        y = min(max(g.y(), avail.y()), avail.y() + avail.height() - h)
        self.setGeometry(x, y, w, h)

    def closeEvent(self, e):
        if self._start_thread is not None and self._start_thread.isRunning():
            self._status("正在抽取样本，请稍候")
            e.ignore()
            return
        th = self._overlay_thread
        if th is not None and th.isRunning():
            th.setParent(None)   # 避免窗口销毁时连带销毁运行中的线程
        self.settings.setValue("train_geom", self.saveGeometry())
        _flush_raw()   # 关闭训练窗口前把未落盘的进度刷到磁盘
        super().closeEvent(e)


def _meta_text(m: dict | None) -> str:
    if not m:
        return ""
    parts = []
    if m.get("type"):
        parts.append(m["type"])
    if m.get("trend"):
        parts.append(m["trend"])
    if m.get("rr") is not None:
        parts.append(f"盈亏比 {m['rr']}")
    if m.get("winrate") is not None:
        parts.append(f"胜率 {m['winrate']}%")
    if m.get("risk"):
        parts.append(f"风险 {m['risk']}")
    return " · ".join(parts)


def _meta_line(m: dict | None) -> str:
    """历史回放时在 K 线视图上简洁展示：信号K、走势类型、风险、盈亏比、胜率。"""
    if not m:
        return ""
    parts = []
    if m.get("type"):
        parts.append(f"信号K {m['type']}")
    if m.get("trend"):
        parts.append(f"走势 {m['trend']}")
    if m.get("risk"):
        parts.append(f"风险 {m['risk']}")
    if m.get("rr") is not None and m.get("rr") != "":
        parts.append(f"盈亏比 {m['rr']}")
    if m.get("winrate") is not None and m.get("winrate") != "":
        parts.append(f"胜率 {m['winrate']}%")
    return " · ".join(parts)
