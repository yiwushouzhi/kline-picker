"""手机端五分钟训练。

流程与电脑端简化版一致：按所选历史日期取该股 5 分钟K线，点「开盘」后逐根
推进（可自动播放 / 暂停 / 下一根），支持主动买卖和挂单买卖：
- 满仓买入，T+1，买入当天不能卖
- 挂单卖出当天没成交，下一交易日开盘按开盘价卖出
- 挂单买入价格触发即成交
资金与日K训练共用同一账户，结算后由调用方写回。
"""
from __future__ import annotations

import json
import os
import threading
import time

import data
from train_store import DeferredWriter

FILE = os.path.join(data.app_data_dir(), "intra_sessions.json")
WATCH_FILE = os.path.join(data.app_data_dir(), "intra_watch.json")
MAX_SESSIONS = 300
FORWARD_DAYS = 5        # 开盘后最多取几个交易日的5分钟K线
STEP_WRITE_GAP = 3.0    # 普通推进最多3秒落盘一次，避免每根K线重写整份文件

_lock = threading.RLock()
_cache: dict = {"data": None}
_writer = DeferredWriter(FILE, _cache)
_wrote_at = [0.0]


def _read_raw() -> dict:
    with _lock:
        d = _cache.get("data")
        if d is not None:
            return d
        try:
            with open(FILE, encoding="utf-8") as f:
                d = json.load(f)
        except Exception:  # noqa: BLE001
            d = None
        if not isinstance(d, dict):
            d = {"seq": 0, "sessions": []}
        d.setdefault("sessions", [])
        if not isinstance(d.get("seq"), int):
            d["seq"] = 0
        _cache["data"] = d
        return d


def _write_raw(d: dict, force: bool = True) -> None:
    """落盘：关键节点立即写，普通推进节流写，避免每根K线重写整份文件。"""
    _cache["data"] = d
    now = time.time()
    if not force and now - _wrote_at[0] < STEP_WRITE_GAP:
        return
    _wrote_at[0] = now
    _writer.schedule(d)


def flush() -> None:
    _writer.flush()


# ---------------- 训练专用自选 ----------------
_watch_lock = threading.Lock()


def list_watch() -> list:
    try:
        with open(WATCH_FILE, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:  # noqa: BLE001
        return []
    return d if isinstance(d, list) else []


def _save_watch(items: list) -> None:
    tmp = WATCH_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False)
        os.replace(tmp, WATCH_FILE)
    except OSError:
        pass


def add_watch(code: str, name: str, date: str) -> list:
    with _watch_lock:
        items = [i for i in list_watch() if i.get("code") != code]
        items.insert(0, {"code": code, "name": name, "date": date,
                         "added": time.time()})
        items = items[:200]
        _save_watch(items)
        return items


def remove_watch(code: str) -> list:
    with _watch_lock:
        items = [i for i in list_watch() if i.get("code") != code]
        _save_watch(items)
        return items


def _bars_of_day(df, day: str) -> list:
    rows = []
    for _, r in df.iterrows():
        t = str(r["date"])[:16]
        if t[:10] != day:
            continue
        rows.append({
            "t": t,
            "o": round(float(r["open"]), 3),
            "h": round(float(r["high"]), 3),
            "l": round(float(r["low"]), 3),
            "c": round(float(r["close"]), 3),
            "v": float(r["volume"] or 0),
        })
    return rows


def load_bars(code: str, date: str) -> tuple[list, list]:
    """取所选日期起连续 FORWARD_DAYS 个交易日的5分钟K线。

    返回 (bars, 该股分钟数据可用交易日列表)。
    """
    try:
        df = data.fetch_kline_min(code, 5, extend_hist=True)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"5分钟数据不可用：{e}") from e
    if df is None or df.empty:
        raise RuntimeError("该股暂无5分钟数据，分钟数据导入后即可开盘")
    df = df.copy()
    df["day"] = df["date"].astype(str).str[:10]
    days = sorted(df["day"].unique().tolist())
    if date not in days:
        raise RuntimeError(f"{date} 没有5分钟数据，当前仅有 "
                           f"{days[0]} 至 {days[-1]}，可先看日K或换日期")
    start = days.index(date)
    picked = days[start:start + FORWARD_DAYS]
    bars = []
    for d in picked:
        bars.extend(_bars_of_day(df, d))
    if not bars:
        raise RuntimeError(f"{date} 没有K线")
    return bars, days


def _figures(s: dict) -> dict:
    cash = float(s.get("cash") or 0)
    shares = float(s.get("shares") or 0)
    bars = s.get("bars") or []
    idx = max(0, min(len(bars) - 1, int(s.get("reveal") or 0)))
    last = float(bars[idx]["c"]) if bars else 0.0
    pos = s.get("pos")
    equity = cash + shares * last
    base = float(s.get("base") or 0)
    return {
        "cash": round(cash, 2),
        "shares": round(shares, 2),
        "last": round(last, 3),
        "equity": round(equity, 2),
        "profit": round(equity - base, 2),
        "return": round((equity - base) / base * 100, 3) if base else 0.0,
        "holding": shares > 0,
        "pos": pos,
        "buy_day": (pos or {}).get("day"),
        "can_sell": bool(pos) and bars
        and str(bars[idx]["t"])[:10] > str((pos or {}).get("day") or ""),
        "day": str(bars[idx]["t"])[:10] if bars else "",
        "time": str(bars[idx]["t"])[-5:] if bars else "",
        "reveal": idx,
        "total": len(bars),
        "status": s.get("status") or "active",
        "order": s.get("order"),
    }


def public(s: dict, with_bars: bool = False) -> dict:
    out = {
        "id": s.get("id"),
        "code": s.get("code"),
        "name": s.get("name"),
        "date": s.get("date"),
        "created": s.get("created"),
        "status": s.get("status"),
        "figures": _figures(s),
        "trades": s.get("trades") or [],
        "result": s.get("result"),
    }
    if with_bars:
        out["bars"] = (s.get("bars") or [])[:int(s.get("reveal") or 0) + 1]
    return out


def _new_id(raw: dict) -> str:
    raw["seq"] = int(raw.get("seq") or 0) + 1
    return f"M{raw['seq']:06d}"


def open_session(code: str, name: str, date: str, base: float) -> dict:
    bars, days = load_bars(code, date)
    with _lock:
        raw = _read_raw()
        sess = {
            "id": _new_id(raw),
            "code": code,
            "name": name,
            "date": date,
            "created": time.time(),
            "status": "active",
            "base": float(base or 100000),
            "cash": float(base or 100000),
            "shares": 0.0,
            "pos": None,
            "bars": bars,
            "reveal": 0,
            "trades": [],
            "order": None,
            "result": None,
        }
        raw["sessions"].append(sess)
        if len(raw["sessions"]) > MAX_SESSIONS:
            raw["sessions"] = raw["sessions"][-MAX_SESSIONS:]
        _write_raw(raw)
        return sess


def get_session(sid: str) -> dict | None:
    raw = _read_raw()
    for s in raw.get("sessions") or []:
        if s.get("id") == sid:
            return s
    return None


def list_sessions(limit: int = 30) -> list:
    raw = _read_raw()
    out = []
    for s in reversed(raw.get("sessions") or []):
        out.append(public(s))
        if len(out) >= limit:
            break
    return out


def _save(s: dict, force: bool = True) -> None:
    # session 是 raw 里的同一个 dict 引用，直接落盘整份文件
    _write_raw(_read_raw(), force=force)


def _execute_buy(s: dict, price: float, when: str, note: str = "") -> dict:
    figs = _figures(s)
    cash = float(s.get("cash") or 0)
    price = float(price)
    if cash <= 0 or price <= 0:
        raise RuntimeError("资金不足")
    shares = cash / price
    n = len([t for t in s.get("trades") or [] if t.get("action") == "buy"]) + 1
    trade = {
        "id": f"{s['id']}-BUY{n:02d}",
        "action": "buy",
        "t": when,
        "day": when[:10],
        "price": round(price, 3),
        "shares": round(shares, 2),
        "cash": round(cash, 2),
    }
    if note:
        trade["note"] = note
    s["cash"] = 0.0
    s["shares"] = shares
    s["pos"] = {"id": trade["id"], "price": round(price, 3), "day": when[:10]}
    s.setdefault("trades", []).append(trade)
    # 买入后挂着的买单作废
    if (s.get("order") or {}).get("action") == "buy":
        s["order"] = None
    return trade


def _execute_sell(s: dict, price: float, when: str, note: str = "") -> dict:
    shares = float(s.get("shares") or 0)
    if shares <= 0:
        raise RuntimeError("当前空仓")
    pos = s.get("pos") or {}
    if when[:10] <= str(pos.get("day") or ""):
        raise RuntimeError("T+1：买入当天不能卖出")
    price = float(price)
    cash = shares * price
    n = len([t for t in s.get("trades") or [] if t.get("action") == "sell"]) + 1
    pnl = shares * (price - float(pos.get("price") or 0))
    trade = {
        "id": f"{s['id']}-SELL{n:02d}",
        "action": "sell",
        "t": when,
        "day": when[:10],
        "price": round(price, 3),
        "shares": round(shares, 2),
        "cash": round(cash, 2),
        "pnl": round(pnl, 2),
        "ret": round(pnl / (shares * float(pos.get("price") or 1)) * 100, 2),
    }
    if note:
        trade["note"] = note
    s["cash"] = cash
    s["shares"] = 0.0
    s["pos"] = None
    s.setdefault("trades", []).append(trade)
    if (s.get("order") or {}).get("action") == "sell":
        s["order"] = None
    return trade


def _check_order(s: dict, bar: dict) -> dict | None:
    """挂单触发：价格碰到挂单价即成交。"""
    order = s.get("order")
    if not isinstance(order, dict):
        return None
    try:
        trig = float(order.get("price") or 0)
    except (TypeError, ValueError):
        return None
    if trig <= 0:
        return None
    o, h, lo = float(bar["o"]), float(bar["h"]), float(bar["l"])
    action = order.get("action")
    kind = order.get("kind")
    price = None
    if kind == "breakout" and h >= trig:
        price = max(o, trig)
    elif kind == "pullback" and lo <= trig:
        price = min(o, trig)
    if price is None:
        return None
    try:
        if action == "buy":
            return _execute_buy(s, price, bar["t"], "挂单成交")
        return _execute_sell(s, price, bar["t"], "挂单成交")
    except RuntimeError:
        s["order"] = None
        return None


def _fill_sell_at_open(s: dict, bar: dict) -> dict | None:
    """挂单卖出当天没成交：下一交易日开盘按开盘价卖出。"""
    order = s.get("order")
    if not isinstance(order, dict) or order.get("action") != "sell":
        return None
    pos = s.get("pos") or {}
    if not pos or bar["t"][:10] <= str(pos.get("day") or ""):
        return None
    try:
        return _execute_sell(s, float(bar["o"]), bar["t"], "次日开盘卖出")
    except RuntimeError:
        s["order"] = None
        return None


def step(s: dict, n: int = 1) -> dict:
    """推进 n 根5分钟K线，返回本次发生的事件。"""
    if s.get("status") != "active":
        return {"events": [], "s": s}
    bars = s.get("bars") or []
    events = []
    for _ in range(max(1, int(n))):
        i = int(s.get("reveal") or 0) + 1
        if i >= len(bars):
            break
        prev_day = str(bars[int(s.get("reveal") or 0)]["t"])[:10]
        bar = bars[i]
        s["reveal"] = i
        if str(bar["t"])[:10] != prev_day:
            hit = _fill_sell_at_open(s, bar)
            if hit:
                events.append({"kind": "sell", "price": hit["price"],
                               "t": bar["t"], "note": "次日开盘卖出"})
                continue
        hit = _check_order(s, bar)
        if hit:
            events.append({"kind": hit["action"], "price": hit["price"],
                           "t": bar["t"], "note": "挂单成交"})
    if int(s.get("reveal") or 0) >= len(bars) - 1:
        s["status"] = "ended"
        s["result"] = _result(s)
    _save(s, force=bool(events) or s.get("status") == "ended")
    return {"events": events, "s": s}


def trade(s: dict, action: str, price: float | None = None) -> dict:
    bar = (s.get("bars") or [])[int(s.get("reveal") or 0)]
    px = float(price if price else bar["c"])
    if action == "buy":
        hit = _execute_buy(s, px, bar["t"])
    else:
        hit = _execute_sell(s, px, bar["t"])
    _save(s)
    return hit


def place_order(s: dict, action: str, kind: str, price: float) -> dict | None:
    if action not in ("buy", "sell") or kind not in ("breakout", "pullback"):
        raise RuntimeError("参数错误")
    figs = _figures(s)
    if action == "buy" and figs["holding"]:
        raise RuntimeError("持仓中，不能挂买入单")
    if action == "sell" and not figs["holding"]:
        raise RuntimeError("空仓，不能挂卖出单")
    if action == "sell" and not figs["can_sell"]:
        raise RuntimeError("买入当天不能卖出，下一交易日再挂")
    bar = (s.get("bars") or [])[int(s.get("reveal") or 0)]
    last = float(bar["c"])
    if kind == "breakout" and price <= last:
        raise RuntimeError("突破价需高于当前价")
    if kind == "pullback" and price >= last:
        raise RuntimeError("回调价需低于当前价")
    s["order"] = {"action": action, "kind": kind,
                  "price": round(float(price), 3), "day": bar["t"][:10]}
    _save(s)
    return s["order"]


def _result(s: dict) -> dict:
    figs = _figures(s)
    return {
        "base": round(float(s.get("base") or 0), 2),
        "equity": figs["equity"],
        "profit": figs["profit"],
        "return": figs["return"],
        "trades": len(s.get("trades") or []),
        "buy_day": s.get("date"),
    }


def close_session(s: dict) -> dict:
    if s.get("status") != "ended":
        s["status"] = "ended"
        s["result"] = _result(s)
        _save(s)
    return s.get("result") or {}
