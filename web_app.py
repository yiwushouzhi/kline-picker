"""手机版（网页）服务端。

复用 data.py / dsl.py 的取数与条件匹配逻辑，提供移动端网页：
条件 + 日期范围 + 股票池筛选、结果列表、日K逐日揭示、收藏夹。

只在标准库上运行（不依赖 PySide6），可直接：
    python web_app.py --port 8080
访问密码优先取环境变量 KLINE_WEB_PASSWORD；未设置时自动生成并写入
web_password.txt（与 web_settings.json 同目录）。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import math
import mimetypes
import os
import pickle
import secrets
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pandas as pd

import data
import deepseek_client as ai
import web_intra
from dsl import (CompiledPattern, PatternError, date_positions, df_to_arrays,
                 match_at, trading_days_in_range)
from train_store import DeferredWriter

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
mimetypes.add_type("application/manifest+json", ".webmanifest")
mimetypes.add_type("image/png", ".png")
SETTINGS_FILE = os.path.join(data.app_data_dir(), "web_settings.json")
PASSWORD_FILE = os.path.join(data.app_data_dir(), "web_password.txt")
FAVORITES_FILE = os.path.join(data.app_data_dir(), "favorites.json")
PATTERNS_FILE = os.path.join(data.app_data_dir(), "patterns.json")
RATINGS_FILE = os.path.join(data.app_data_dir(), "ratings.json")
GRADES_FILE = os.path.join(data.app_data_dir(), "grades.json")
PLANS_FILE = os.path.join(data.app_data_dir(), "plans.json")
TRAIN_FILE = os.path.join(data.app_data_dir(), "train_sessions.json")
RULES_FILE = os.path.join(data.app_data_dir(), "rules.json")

DEFAULT_FAV_FOLDER = "默认收藏夹"
REVEAL_AFTER_BARS = 5        # 与电脑版 chart.REVEAL_AFTER_BARS 保持一致
PRE_BARS = 220               # 手机端只下发命中日前后一段，控制传输体积
KLINE_LOOKBACK_DAYS = 780    # 图表要显示年线(250日)，往前多取一段，保证整屏都有值

# 操作系统（按收藏夹）与个股操作（按收藏夹+个股）字段。
FOLDER_PLAN_FIELDS = (
    "selection_standard", "buy", "stop_loss", "take_profit",
    "follow_response", "market_trend", "sector_trend",
)
STOCK_PLAN_FIELDS = (
    "stock_trend", "buy", "stop_loss", "take_profit",
    "follow_response", "market_trend", "sector_trend",
)
FOLDER_PLAN_LABELS = {
    "selection_standard": "选图标准",
    "buy": "买入位",
    "stop_loss": "止损位",
    "take_profit": "止盈位",
    "follow_response": "跟随应对",
    "market_trend": "大盘走势",
    "sector_trend": "板块走势",
}
STOCK_PLAN_LABELS = {
    "stock_trend": "个股走势",
    "buy": "买入位",
    "stop_loss": "止损位",
    "take_profit": "止盈位",
    "follow_response": "跟随应对",
    "market_trend": "大盘走势",
    "sector_trend": "板块走势",
}
MAX_MATCHES = 5000
FETCH_WORKERS = 4            # 单次筛选取数并发，避免打满小内存服务器
JOB_MAX_SECONDS = 1800       # 单个筛选任务最长运行时间
JOB_IDLE_STOP = 180          # 页面超过这么久没来取进度，自动停止（防遗留任务堆积）
_fetch_slot = threading.Semaphore(3)
COOKIE_NAME = "kp_session"
SESSION_DAYS = 7
MAX_BODY = 16 * 1024 * 1024

# AI 统计：与电脑版 main.py 保持一致
STATS_PRE_BARS = 3
STATS_FWD_BARS = 8
STATS_MAX_SAMPLES = 80

# 双盲训练
TRAIN_BASE_DEFAULT = 100000      # 默认模拟本金（满仓进出，无需设置仓位）
TRAIN_PRE_BARS_DEFAULT = 60      # 默认起点前预显 K 线数
TRAIN_FWD_BARS_DEFAULT = 120     # 默认起点后至少要有多少根可揭示
TRAIN_MAX_SESSIONS = 1000        # 历史记录上限，超出删最旧
TRAIN_PICK_TRIES = 40            # 随机选股+选起点的重试次数
TRAIN_PICK_SECONDS = 25          # 抽取样本的总时长上限（秒），防止请求长时间挂住
_train_lock = threading.Lock()

# 可叠加的指数（代码, 名称, 东财 secid）
INDEX_LIST = [
    ("000001", "上证指数", "1.000001"),
    ("399001", "深证成指", "0.399001"),
    ("399006", "创业板指", "0.399006"),
    ("000300", "沪深300", "1.000300"),
    ("000905", "中证500", "1.000905"),
    ("000688", "科创50", "1.000688"),
]

DEFAULT_APP = {
    "theme": "dark",
    "accent": "#e5484d",
    "density": "normal",
    "font_size": 15,
    "chart_bg": "",
    "up": "#e2575f",
    "down": "#2fa88a",
    "ma_periods": [5, 10, 20, 30, 120, 250],
    "ma_colors": ["#e6c07b", "#6cb6ff", "#c58fd6", "#59b8c4",
                  "#e08a5f", "#8fbf6f"],
    "ma_width": 1.2,
}
THEME_KEYS = ("dark", "light", "eye")
DENSITY_KEYS = ("compact", "normal", "loose")
DEFAULT_AI = {
    "provider": "DeepSeek",
    "base_url": ai.API_URL,
    "model": ai.DEFAULT_MODEL,
    "key": "",
}

_state_lock = threading.Lock()
_init_lock = threading.Lock()
_settings: dict | None = None
_login_fails: dict = {}       # ip -> [失败次数, 解禁时间]
_trade_cache: dict[str, tuple] = {}   # date -> (时间戳, 是否开市)
_trade_lock = threading.Lock()
_plans_lock = threading.Lock()
_fav_lock = threading.RLock()
_plans_cache: dict | None = None


# ---------------------------------------------------------------- 本地存储

def _load_settings() -> dict:
    global _settings
    with _state_lock:
        if _settings is not None:
            return dict(_settings)
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            d = json.load(f)
        d = d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        d = {}
    with _state_lock:
        _settings = d
    return dict(d)


def _save_settings(d: dict):
    global _settings
    with _state_lock:
        _settings = dict(d)
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
    except Exception:  # noqa: BLE001
        pass


def _secret() -> bytes:
    d = _load_settings()
    s = str(d.get("secret") or "")
    if s:
        return s.encode()
    with _init_lock:
        d = _load_settings()
        s = str(d.get("secret") or "")
        if not s:
            s = secrets.token_hex(32)
            d["secret"] = s
            _save_settings(d)
    return s.encode()


def _password() -> str:
    env = os.environ.get("KLINE_WEB_PASSWORD", "").strip()
    if env:
        return env
    d = _load_settings()
    pwd = str(d.get("password") or "")
    if pwd:
        return pwd
    with _init_lock:
        d = _load_settings()
        pwd = str(d.get("password") or "")
        if not pwd:
            pwd = secrets.token_urlsafe(6)
            d["password"] = pwd
            _save_settings(d)
            try:
                with open(PASSWORD_FILE, "w", encoding="utf-8") as f:
                    f.write(pwd)
            except Exception:  # noqa: BLE001
                pass
    return pwd


def _make_token() -> str:
    exp = str(int(time.time()) + SESSION_DAYS * 86400)
    sig = hmac.new(_secret(), exp.encode(), hashlib.sha256).hexdigest()[:32]
    return base64.urlsafe_b64encode(f"{exp}.{sig}".encode()).decode().rstrip("=")


def _token_ok(tok: str) -> bool:
    if not tok:
        return False
    try:
        raw = base64.urlsafe_b64decode(tok + "=" * (-len(tok) % 4)).decode()
        exp, sig = raw.split(".", 1)
        if int(exp) < time.time():
            return False
        want = hmac.new(_secret(), exp.encode(), hashlib.sha256).hexdigest()[:32]
        return hmac.compare_digest(sig, want)
    except Exception:  # noqa: BLE001
        return False


def _ensure_uids(items: list) -> bool:
    """给每条收藏分配全局唯一标识码（旧数据迁移）。"""
    mx = 0
    for it in items:
        u = str(it.get("uid") or "").strip()
        if u.startswith("K") and u[1:].isdigit():
            mx = max(mx, int(u[1:]))
    seen = set()
    changed = False
    for it in items:
        u = str(it.get("uid") or "").strip()
        if not u or u in seen:
            mx += 1
            u = f"K{mx:06d}"
            it["uid"] = u
            changed = True
        seen.add(u)
    return changed


def _read_fav_data():
    """返回 (folders, items)，兼容电脑版的旧格式；顺带补齐标识码。"""
    with _fav_lock:
        try:
            with open(FAVORITES_FILE, encoding="utf-8") as f:
                d = json.load(f)
        except Exception:  # noqa: BLE001
            d = None
        if isinstance(d, list):
            folders = [DEFAULT_FAV_FOLDER]
            items = [dict(x, folder=DEFAULT_FAV_FOLDER) for x in d
                     if isinstance(x, dict)]
        elif isinstance(d, dict):
            folders = [str(x) for x in (d.get("folders") or [])]
            items = [x for x in (d.get("items") or []) if isinstance(x, dict)]
            for it in items:
                it.setdefault("folder", DEFAULT_FAV_FOLDER)
                if it["folder"] not in folders:
                    folders.append(it["folder"])
            if not folders:
                folders = [DEFAULT_FAV_FOLDER]
        else:
            folders, items = [DEFAULT_FAV_FOLDER], []
        if _ensure_uids(items):
            _write_fav_data(folders, items)
        return folders, items


def _write_fav_data(folders: list, items: list):
    with _fav_lock:
        _ensure_uids(items)
        try:
            with open(FAVORITES_FILE, "w", encoding="utf-8") as f:
                json.dump({"folders": folders, "items": items}, f,
                          ensure_ascii=False, indent=2)
        except Exception:  # noqa: BLE001
            pass


def _load_patterns_file() -> dict:
    try:
        with open(PATTERNS_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save_patterns_file(d: dict):
    try:
        with open(PATTERNS_FILE, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
    except Exception:  # noqa: BLE001
        pass


def _read_ratings() -> dict:
    """评级绑定：{收藏标识码: A-F}。"""
    try:
        with open(RATINGS_FILE, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:  # noqa: BLE001
        return {}
    if not isinstance(d, dict):
        return {}
    return {str(k): str(v) for k, v in d.items()
            if str(v) in ("A", "B", "C", "D", "E", "F")}


def _write_ratings(d: dict):
    try:
        with open(RATINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
    except Exception:  # noqa: BLE001
        pass


def _read_grades_raw() -> dict:
    try:
        with open(GRADES_FILE, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:  # noqa: BLE001
        return {"schemes": {}, "folder_schemes": {}}
    if not isinstance(d, dict):
        return {"schemes": {}, "folder_schemes": {}}
    schemes = d.get("schemes") if isinstance(d.get("schemes"), dict) else {}
    folders = (d.get("folder_schemes")
               if isinstance(d.get("folder_schemes"), dict) else {})
    return {"schemes": schemes, "folder_schemes": folders}


def _read_grades() -> dict:
    """等级标准：{选股条件名: {name, reqs:{A-F}}}。"""
    schemes = _read_grades_raw()["schemes"]
    out = {}
    for pat, item in schemes.items():
        if not isinstance(item, dict):
            continue
        reqs = item.get("reqs") if isinstance(item.get("reqs"), dict) else {}
        out[str(pat)] = {
            "name": str(item.get("name") or "").strip(),
            "reqs": {g: str(reqs.get(g) or "").strip() for g in "ABCDEF"},
        }
    return out


def _read_folder_grades() -> dict:
    """收藏夹指定的评价标准：{收藏夹: 选股条件名}。"""
    raw = _read_grades_raw()["folder_schemes"]
    return {str(k): str(v) for k, v in raw.items() if str(v)}


def _write_grades(schemes: dict, folder_schemes: dict | None = None):
    if folder_schemes is None:
        folder_schemes = _read_folder_grades()
    try:
        with open(GRADES_FILE, "w", encoding="utf-8") as f:
            json.dump({"schemes": schemes, "folder_schemes": folder_schemes},
                      f, ensure_ascii=False, indent=2)
    except Exception:  # noqa: BLE001
        pass


def _default_plans() -> dict:
    return {"folder_plans": {}, "stock_plans": {}, "progress": {}}


# ===================== 训练规则 =====================

RULES_MAX = 20000
DEFAULT_RULES = """一、资金与仓位
1. 满仓进出，不设仓位，每笔买入单独记账。
2. 买入或挂条件单前，必须填完五项建仓记录：信号K、走势类型、风险、盈亏比、胜率。
3. 买入当天不能卖出（T+1），条件单成交当天同样不能卖出。

二、止盈止损
4. 买入后必须先设好止盈止损，才能进入下一日。
5. 已确认的止盈止损只能上移，不能下移。
6. 止损可以设在买入价上方（保本止损）或下方，只要低于止盈价。
7. 盘中触及自动成交，跳空按开盘价成交；同一根K线同时触及，止损优先。

三、条件单
8. 条件单分突破、回调两类，触发后自动成交；空仓挂买入单，持仓挂卖出单。
9. 卖出单当天没成交，下一交易日开盘按开盘价卖出。
10. 买入条件单成交后要立刻设置止盈止损。

四、复盘
11. 每一笔建仓都记为训练历史，可回放并写复盘笔记。
12. 资金跨局结转，新一局本金为上一局结算后的总资金。"""

_rules_lock = threading.Lock()


def _read_rules() -> dict:
    try:
        with open(RULES_FILE, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:  # noqa: BLE001
        d = {}
    if not isinstance(d, dict):
        d = {}
    content = d.get("content")
    if not isinstance(content, str) or not content.strip():
        content = DEFAULT_RULES
    try:
        updated = float(d.get("updated") or 0)
    except (TypeError, ValueError):
        updated = 0.0
    return {"content": content, "updated": updated}


def _save_rules(content: str) -> dict:
    d = {"content": content, "updated": time.time()}
    with _rules_lock:
        try:
            with open(RULES_FILE, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False, indent=2)
        except Exception:  # noqa: BLE001
            pass
    return d


# ===================== 双盲 K 线训练 =====================

_train_cache: dict = {"key": None, "data": None}
# 五分钟训练选股扫描任务：按当日成交额排序需要逐股日K，放后台跑并回报进度
_INTRA_SCANS: dict = {}
_INTRA_SCAN_LOCK = threading.Lock()
_INTRA_SCAN_SEQ = [0]
INTRA_SCAN_WORKERS = 10      # 并发取日K，太高容易触发行情接口风控
INTRA_SCAN_KEEP = 4          # 最多保留几个任务的结果
INTRA_LIST_LIMIT = 800       # 最多返回给前端的条数（按成交额降序）
# 写盘走后台合并线程，避免每一次 reveal / trade 都同步序列化整份文件
_train_writer = DeferredWriter(TRAIN_FILE, _train_cache)


def _read_train_raw() -> dict:
    # 写盘改为后台后，磁盘可能暂时落后于内存；只要内存里有数据就直接返回，
    # 不再用文件时间戳校验，否则后台落盘的瞬间会从磁盘重载旧快照覆盖新数据
    d = _train_cache.get("data")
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
    _train_cache["data"] = d
    return d


def _write_train_raw(d: dict):
    """登记写盘：缓存立即生效，真正的序列化放到后台线程合并落盘。

    手机端每点一次「下一日」都会调用 reveal，若同步 json.dump 整份几 MB 的
    历史文件（100 局约 0.5 秒），请求会被阻塞，点快了还会排队，表现为卡顿。
    改为后台写盘后，请求只付出一次 deepcopy 快照的代价，立即返回。
    """
    _train_writer.schedule(d)


def _flush_train_raw():
    """同步落盘：结束 / 删除 / 重置 / 进程退出时调用，确保不丢数据。"""
    _train_writer.flush()


# 揭示进度写盘节流：历史文件已有 9MB 时，一次 json.dumps 要 0.5 秒 CPU，
# 每点一次「下一日」都重写整份文件会拖慢整个服务，所以普通推进最多 5 秒写一次，
# 有成交 / 买卖 / 设置止盈止损等关键节点仍然立即写。
REVEAL_WRITE_GAP = 5.0
_reveal_wrote_at = [0.0]


def _write_train_progress(d: dict, force: bool = False) -> None:
    now = time.time()
    if not force and now - _reveal_wrote_at[0] < REVEAL_WRITE_GAP:
        return
    _reveal_wrote_at[0] = now
    _write_train_raw(d)


def _train_new_id(raw: dict) -> str:
    raw["seq"] = int(raw.get("seq") or 0) + 1
    return f"T{raw['seq']:06d}"


def _train_close_price(chart: dict, date: str):
    """从训练图表中取某日收盘价（不存在返回 None）。"""
    dates = chart.get("dates") or []
    close = chart.get("close") or []
    if date in dates:
        idx = dates.index(date)
        if idx < len(close) and close[idx] is not None:
            return float(close[idx])
    return None


def _train_stats(session: dict) -> dict:
    """根据交易记录 + 图表收盘价计算：收益率/收益额/胜率等。"""
    chart = session.get("chart") or {}
    dates = chart.get("dates") or []
    close = chart.get("close") or []
    base = float(session.get("base") or TRAIN_BASE_DEFAULT)
    trades = sorted(session.get("trades") or [],
                    key=lambda t: (t.get("date", ""), t.get("ts", 0)))
    cash = base
    shares = 0.0
    open_pos = None          # {date, price, cost, id}
    closed = []              # {buy_id, buy_date, sell_date, pnl, ret, win}
    last_close = close[-1] if close and close[-1] is not None else None
    if close:
        # 估值日：进行中按已揭示K线；已结束按结束当日（老数据无记录则按最后一根）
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
            price = _train_close_price(chart, t.get("date", ""))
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
    # 未平仓按最后一根收盘价估值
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
        "return": round(ret_total * 100, 3),       # 百分比
        "holding": shares > 0,
        "open_position": ({"id": open_pos["id"], "date": open_pos["date"],
                           "price": open_pos["price"]} if open_pos else None),
        "trades": len(trades),
        "closed": len(closed),
        "wins": wins,
        "winrate": round(wins / len(closed) * 100, 1) if closed else 0.0,
        "rounds": closed,
    }


def _train_curve_step(cap: float, r: dict):
    """按一笔建仓更新资金：已平仓用成交价，未平仓用当前浮动收益。"""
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


def _train_curve_label(r: dict) -> str:
    label = r.get("sell_date") or r.get("buy_date") or ""
    if r.get("status") == "holding":
        label += "（持仓中）"
    return label


def _train_equity_curve(session: dict) -> dict:
    """账户权益随每一笔交易（建仓→平仓）变化的曲线。"""
    base = float(session.get("base") or TRAIN_BASE_DEFAULT)
    cap = base
    values = [round(base, 2)]
    labels = ["起点"]
    for r in _train_rounds(session):
        nxt = _train_curve_step(cap, r)
        if nxt is None:
            continue
        cap = nxt
        values.append(round(cap, 2))
        labels.append(_train_curve_label(r))
    return {"base": round(base, 2), "dates": labels, "values": values,
            "trades": len(values) - 1}


def _train_account_curve(raw: dict) -> dict:
    """全部训练按时间顺序累计的账户总资金曲线（每笔交易一个点）。"""
    sessions = sorted(raw.get("sessions") or [],
                      key=lambda s: s.get("created") or 0)
    # 重置资金后曲线从新本金重新开始，只统计重置之后的局
    cut = float(raw.get("curve_start") or 0)
    if cut:
        sessions = [s for s in sessions
                    if float(s.get("created") or 0) >= cut]
    cap = float(raw.get("capital") or TRAIN_BASE_DEFAULT)
    if not sessions:
        return {"base": round(cap, 2), "values": [], "dates": [],
                "trades": 0, "sessions": 0}
    base = float(sessions[0].get("base") or cap)
    values = [round(base, 2)]
    labels = ["起点"]
    n_trades = 0
    cap = base
    for s in sessions:
        # 以每局实际本金为准（重置资金后自动接上）
        sb = float(s.get("base") or cap)
        if abs(sb - cap) > 0.01:
            cap = sb
            values.append(round(cap, 2))
            labels.append("本金")
        try:
            rounds = _train_rounds(s)
        except Exception:  # noqa: BLE001
            continue
        for r in rounds:
            nxt = _train_curve_step(cap, r)
            if nxt is None:
                continue
            cap = nxt
            values.append(round(cap, 2))
            labels.append(_train_curve_label(r))
            n_trades += 1
    return {"base": round(base, 2), "dates": labels, "values": values,
            "trades": n_trades, "sessions": len(sessions)}


def _train_meta_options(raw: dict, limit: int = 8) -> dict:
    """建仓记录下拉候选：历史上填得最多的 8 条。"""
    from collections import Counter
    cnt = {"type": Counter(), "trend": Counter(),
           "risk": Counter(), "rr": Counter(), "winrate": Counter()}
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
        # 次数降序；同次数按字典序，保证结果稳定
        top = sorted(c.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
        out[k] = [v for v, _ in top]
    return out


def _train_meta_user_opts(raw: dict) -> dict:
    """用户在正式训练前设置的下拉候选：信号K、走势类型、风险。

    未设置时返回空 dict，前端用默认候选打底。每项最长 24 字，每类最多 40 项。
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


TRAIN_META_KEYS = ("type", "trend", "risk", "rr", "winrate")


def _train_meta_req(raw: dict) -> dict:
    """五项建仓记录是否必填；未设置时默认全部必填（与电脑端一致）。"""
    m = raw.get("meta_req") if isinstance(raw, dict) else None
    out = {}
    for k in TRAIN_META_KEYS:
        v = m.get(k) if isinstance(m, dict) else None
        out[k] = True if v is None else bool(v)
    return out


def _train_save_meta_user_opts(opts: dict) -> dict:
    """把用户设置的下拉候选与必填开关写回 train_sessions.json 顶层。"""
    raw = _read_train_raw()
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
    req = opts.get("req")
    if isinstance(req, dict):
        raw["meta_req"] = {k: bool(req.get(k, True)) for k in TRAIN_META_KEYS}
    _write_train_raw(raw)
    return clean


def _train_meta(raw):
    """建仓记录：信号K、走势类型、盈亏比、胜率（都可选，但前端要求必填）。"""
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


def _train_auto_buy(session: dict, old_idx: int, new_idx: int):
    """条件单：新揭示的K线逐根检查触发价，满足条件即满仓买入。

    突破买入按 max(开盘, 触发价) 成交，回调买入按 min(开盘, 触发价) 成交，
    跳空时以开盘价成交（更真实）。成交后停在触发当日，等待设置止盈止损。
    """
    order = session.get("order")
    if not isinstance(order, dict) or order.get("action") == "sell":
        return None
    kind = order.get("type")
    try:
        trig = float(order.get("price") or 0)
    except (TypeError, ValueError):
        return None
    if trig <= 0 or kind not in ("breakout", "pullback"):
        return None
    if _train_stats(session).get("holding"):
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


def _train_auto_execute(session: dict, old_idx: int, new_idx: int):
    """新揭示的K线逐根检查：盘中触及止损/止盈即按该价位成交。

    同一根K线两者都触及时按止损优先（保守）；跳空则按开盘价成交。
    """
    chart = session.get("chart") or {}
    dates = chart.get("dates") or []
    open_p = _train_stats(session).get("open_position")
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
            # 已按止盈止损平仓，挂着的卖出单同时作废
            if (session.get("order") or {}).get("action") == "sell":
                session.pop("order", None)
            chart["reveal_end"] = i
            return {"kind": kind, "date": dates[i],
                    "price": round(price, 3), "trade_id": trade["id"]}
    return None


def _train_trade_missing_levels(session: dict, trade_id) -> bool:
    """持仓还没设止盈止损时返回 True，用于拦住继续揭示。"""
    for t in session.get("trades") or []:
        if t.get("id") == trade_id:
            return (t.get("take_profit") is None
                    or t.get("stop_loss") is None)
    return False


def _train_auto_sell(session: dict, old_idx: int, new_idx: int):
    """卖出条件单：当天按触发价成交；当天没成交，下一交易日开盘按开盘价卖出。

    挂单日之后的第一个交易日按触发价（突破 / 回调）判断，仍未成交就再往后
    一天开盘直接卖，避免挂单价永远等不到。
    """
    order = session.get("order")
    if not isinstance(order, dict) or order.get("action") != "sell":
        return None
    open_p = _train_stats(session).get("open_position")
    if not open_p:
        return None
    chart = session.get("chart") or {}
    dates = chart.get("dates") or []
    try:
        trig = float(order.get("price") or 0)
    except (TypeError, ValueError):
        return None
    if trig <= 0:
        return None
    try:
        op_idx = dates.index(open_p.get("date"))
    except ValueError:
        op_idx = -1
    try:
        order_idx = dates.index(order.get("date"))
    except ValueError:
        order_idx = old_idx
    first_idx = order_idx + 1        # 挂单后的第一个交易日
    # T+1：买入当天不能卖，跳过买入K线及之前
    for i in range(max(old_idx + 1, op_idx + 1), new_idx + 1):
        if i >= len(dates):
            break
        o = chart["open"][i]
        h = chart["high"][i]
        lo = chart["low"][i]
        if o is None or h is None or lo is None:
            continue
        price = None
        if i <= first_idx:
            if order.get("type") == "breakout" and float(h) >= trig:
                price = max(float(o), trig)
            elif order.get("type") == "pullback" and float(lo) <= trig:
                price = min(float(o), trig)
        if price is None and i > first_idx:
            price = float(o)         # 挂单当天没成交：次日开盘按开盘价卖
        if price is None:
            continue
        n = len([t for t in session.get("trades") or []
                 if t.get("action") == "sell"]) + 1
        sid = session.get("id") or ""
        session.setdefault("trades", []).append({
            "id": f"{sid}-SELL{n:02d}", "action": "sell", "date": dates[i],
            "price": round(price, 3), "ts": time.time(), "auto": "order"})
        session.pop("order", None)
        chart["reveal_end"] = i
        return {"kind": "order_sell", "date": dates[i],
                "price": round(price, 3)}
    return None


def _train_settle_at_last(session: dict):
    """K线已到底：持仓按最后一根（结束日）收盘价结算卖出。"""
    chart = session.get("chart") or {}
    dates = chart.get("dates") or []
    close = chart.get("close") or []
    if not dates:
        return None
    if not _train_stats(session).get("open_position"):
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


def _train_rounds(session: dict) -> list:
    """把一次训练拆成「每一笔建仓」的记录，供历史列表使用。"""
    st = _train_stats(session)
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


def _train_round_public(session: dict, buy_id: str, post_bars: int = 5) -> dict:
    """单笔建仓回放：返回 {session, chart}，图上标出建仓与卖出K线。"""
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
                # 取该笔之后的第一次卖出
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
    chart["reveal_after"] = 0
    markers = [{"idx": buy_idx, "price": buy["price"], "type": "buy"}]
    if sell is not None:
        markers.append({"idx": sell_idx, "price": sell["price"], "type": "sell"})
    chart["markers"] = markers
    if not ended:
        chart = _train_mask_chart(chart)
        chart["markers"] = markers
    st = _train_stats(session)
    sess = {
        "id": session.get("id"),
        "start_date": session.get("start_date"),
        "base": st["base"],
        "status": session.get("status"),
    }
    if ended:
        sess["code"] = session.get("code")
        sess["name"] = session.get("name")
    row = next((r for r in _train_rounds(session) if r["id"] == buy_id), None)
    return {"session": sess, "round": row, "chart": chart}


def _train_mask_chart(chart: dict) -> dict:
    """双盲：隐藏真实代码/名称/来源等可识别字段。"""
    out = dict(chart)
    out["code"] = ""
    out["name"] = "双盲训练"
    out["source"] = ""
    out["match_date"] = chart.get("match_date") or ""
    return out


def _train_session_public(session: dict, include_chart: bool) -> dict:
    """返回给前端的会话：{session, chart}，未结束时图表脱敏。"""
    ended = session.get("status") == "ended"
    st = _train_stats(session)
    sess = {
        "id": session.get("id"),
        "created": session.get("created"),
        "start_date": session.get("start_date"),
        "pre_bars": session.get("pre_bars"),
        "forward_days": session.get("forward_days"),
        "base": st["base"],
        "status": session.get("status"),
        "stats": st,
        "trades": session.get("trades") or [],
        "order": session.get("order"),
        "curve": _train_equity_curve(session),
    }
    if ended:
        sess["code"] = session.get("code")
        sess["name"] = session.get("name")
    out: dict = {"session": sess}
    if include_chart:
        chart = session.get("chart") or {}
        if ended:
            # 查看历史：揭示全部 K 线
            full = dict(chart)
            n = len(full.get("dates") or [])
            full["reveal_end"] = max(0, n - 1)
            out["chart"] = full
        else:
            masked = _train_mask_chart(chart)
            # 重新打开进行中的训练：揭示到最远一笔交易日（至少到起点）
            dates = masked.get("dates") or []
            reveal = int(masked.get("reveal_end") or 0)
            for t in sess["trades"]:
                d = t.get("date")
                if d and d in dates:
                    reveal = max(reveal, dates.index(d))
            masked["reveal_end"] = reveal
            out["chart"] = masked
    return out


def _train_kline_payload(code: str, name: str, start_date: str,
                         pre_bars: int, forward_days: int,
                         mas: list) -> tuple[dict, int]:
    """取训练用 K线，返回 (payload, 全量 df 的 match_idx)。

    payload 只下发起点前 pre_bars 根到末尾；reveal_end 指向起点（盲）。
    """
def _train_kline_payload(code: str, name: str, start_date: str,
                         pre_bars: int, forward_days: int,
                         mas: list, date_end: str = "") -> tuple[dict, int]:
    """取训练用 K线，返回 (payload, 全量 df 的 match_idx)。

    payload 只下发起点前 pre_bars 根到末尾；reveal_end 指向起点（盲）。
    date_end 用于覆盖整个起点日期范围的取数窗口。
    """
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
    # 前复权数据在早期可能被累计分红打成负价（如 603444 吉比特），这类样本不能训练
    try:
        lowest = float(min(df["low"].min(), df["open"].min(),
                           df["high"].min(), df["close"].min()))
    except (KeyError, TypeError, ValueError):
        lowest = 1.0
    if lowest <= 0:
        raise RuntimeError("前复权价格异常（出现负价），换一只股票")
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
        "code": code,
        "name": name,
        "dates": dates,
        "match_idx": match_idx - start,
        "reveal_end": match_idx - start,   # 盲：只揭示到起点
        "reveal_after": 0,
        "match_date": start_date,
        "source": str(df.attrs.get("source") or ""),
        "mas": list(mas),
        "open": _num_list(d["open"]),
        "high": _num_list(d["high"]),
        "low": _num_list(d["low"]),
        "close": _num_list(d["close"]),
        "volume": _num_list(d["volume"], 0),
        "pct": _num_list(d["pct"], 2) if "pct" in d.columns else [],
        "turnover": _num_list(d["turnover"], 2)
        if "turnover" in d.columns else [],
    }
    for w in mas:
        out[f"ma{w}"] = _num_list(d[f"ma{w}"])
    return out, match_idx


def _train_pick_sample(pool: dict, date_start: str, date_end: str,
                       pre_bars: int, forward_days: int,
                       mas: list) -> dict:
    """随机选股 + 在日期范围内随机选起点，返回 {stock, start_date, chart}。"""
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
    import random
    rng = random.Random()
    tried = set()
    # 逐只股票取数可能很慢（数据源限流时尤甚），设总时长上限避免请求一直挂着
    deadline = time.monotonic() + TRAIN_PICK_SECONDS
    for _ in range(TRAIN_PICK_TRIES):
        if time.monotonic() > deadline:
            break
        avail = [s for s in stocks if s["code"] not in tried]
        if not avail:
            break
        stock = rng.choice(avail)
        tried.add(stock["code"])
        try:
            chart, _mi = _train_kline_payload(
                stock["code"], stock["name"], date_start, pre_bars,
                forward_days, mas, date_end)
        except Exception:  # noqa: BLE001
            continue
        # 在 [date_start, date_end] 内重新随机一个起点（满足前后都有足够K线）
        dates = chart["dates"]
        candidates = [i for i, dt in enumerate(dates)
                      if date_start <= dt <= date_end
                      and i >= pre_bars
                      and len(dates) - 1 - i >= forward_days]
        if not candidates:
            continue
        # 用该股全量数据重算 chart（起点可能不同）：直接在已有 chart 上调整
        target = rng.choice(candidates)
        # 重新切片：以 target 为新 match_idx，向前 pre_bars，向后 forward_bars
        start_i = max(0, target - pre_bars)
        end_i = min(len(dates), target + forward_days + 1)
        new_dates = dates[start_i:end_i]
        off = start_i
        out = {
            "code": stock["code"], "name": stock["name"],
            "dates": new_dates,
            "match_idx": target - off,
            "reveal_end": target - off,
            "reveal_after": 0,
            "match_date": new_dates[target - off],
            "source": chart.get("source") or "",
            "mas": list(mas),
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


def _train_resolve_pool(pool: dict) -> list:
    if pool.get("mode") == "custom":
        codes = [str(c).strip() for c in (pool.get("codes") or [])
                 if str(c).strip().isdigit() and len(str(c).strip()) == 6]
        names = data.fetch_names(codes)
        return [{"code": c, "name": names.get(c, c)} for c in codes]
    if pool.get("mode") == "all":
        return data.filter_universe(data.fetch_all_ashare(),
                                    pool.get("exclude") or {})
    return data.fetch_stock_list(int(pool.get("n", 300)))



def _intra_amount_item(stock: dict, date: str, beg: str, end: str) -> dict:
    """取一只股票在所选日期的成交额/收盘/涨跌幅，用于排序。停牌或取数失败给空额。"""
    code, name = stock["code"], stock["name"]
    item = {"code": code, "name": name, "amount": None,
            "close": None, "pct": None}
    try:
        df = data.fetch_kline(code, beg, end)
        if df is None or df.empty:
            return item
        days = df["date"].astype(str).str[:10]
        rows = df[days == date]
        if rows.empty:
            # 周末/节假日或当天停牌：退回最近一个交易日，并标出实际日期
            rows = df[days <= date].tail(1)
            if rows.empty:
                return item
            item["day"] = str(rows.iloc[-1]["date"])[:10]
        r = rows.iloc[-1]
        amount = r.get("amount")
        close = r.get("close")
        pct = r.get("pct")
        item["amount"] = (float(amount)
                          if amount is not None and not pd.isna(amount) else None)
        if item["amount"] is None:
            # 备用源（腾讯/新浪）不给成交额：用 成交量(手)×100×典型价 估算，
            # 只用于排序和展示，标注 est 让前端提示为约值
            vol = r.get("volume")
            if vol is not None and not pd.isna(vol):
                typical = (float(r["high"]) + float(r["low"])
                           + float(r["close"])) / 3
                item["amount"] = float(vol) * 100 * typical
                item["est"] = True
        item["close"] = (round(float(close), 3)
                         if close is not None and not pd.isna(close) else None)
        item["pct"] = (round(float(pct), 2)
                       if pct is not None and not pd.isna(pct) else None)
    except Exception:  # noqa: BLE001
        pass
    return item


def _intra_scan_run(job: dict, pool: dict, date: str) -> None:
    """后台扫描：按股票池逐股取日K，得到所选日期的成交额并排序。"""
    try:
        stocks = _train_resolve_pool(pool)
        if pool.get("mode") != "custom":
            # 活跃股/全部A股都支持剔除 ST、科创、创业、北证
            stocks = data.filter_universe(stocks, pool.get("exclude") or {})
        # 列表源偶尔只给代码：先用全A名单（有本地缓存）补名称，再查名称接口
        missing = [s["code"] for s in stocks
                   if not s.get("name") or s["name"] == s["code"]]
        if missing:
            names = {}
            try:
                for it in data.fetch_all_ashare():
                    names[it["code"]] = it["name"]
            except Exception:  # noqa: BLE001
                pass
            left = [c for c in missing if not names.get(c)]
            if left:
                try:
                    names.update(data.fetch_names(left))
                except Exception:  # noqa: BLE001
                    pass
            for s in stocks:
                if names.get(s["code"]):
                    s["name"] = names[s["code"]]
    except Exception as e:  # noqa: BLE001
        job["error"] = f"股票池获取失败：{e}"
        job["finished"] = True
        return
    job["total"] = len(stocks)
    if not stocks:
        job["error"] = "股票池为空"
        job["finished"] = True
        return
    ref = datetime.strptime(date, "%Y-%m-%d")
    beg = (ref - timedelta(days=400)).strftime("%Y%m%d")
    end = ref.strftime("%Y%m%d")
    with ThreadPoolExecutor(max_workers=INTRA_SCAN_WORKERS) as ex:
        futures = [ex.submit(_intra_amount_item, s, date, beg, end)
                   for s in stocks]
        for f in as_completed(futures):
            try:
                item = f.result()
            except Exception:  # noqa: BLE001
                continue
            job["items"].append(item)
            job["done"] += 1
    job["finished"] = True


def _intra_name(code: str) -> str:
    """名称查询：接口失败时退回全A名单缓存，避免界面上只剩代码。"""
    try:
        n = data.fetch_names([code]).get(code)
        if n:
            return n
    except Exception:  # noqa: BLE001
        pass
    try:
        for it in data.fetch_all_ashare():
            if it["code"] == code:
                return it["name"]
    except Exception:  # noqa: BLE001
        pass
    return code


def _intra_day_payload(code: str, date: str) -> dict:
    """截至所选日期的日K预览（不含之后的数据），带均线。"""
    ref = datetime.strptime(date, "%Y-%m-%d")
    beg = (ref - timedelta(days=400)).strftime("%Y%m%d")
    df = data.fetch_kline(code, beg, ref.strftime("%Y%m%d"))
    if df is None or df.empty:
        raise RuntimeError("没有日K数据")
    df = df[df["date"].astype(str).str[:10] <= date].tail(120)
    name = _intra_name(code)
    mas = _appearance()["ma_periods"]
    df = data.add_ma(df, windows=tuple(mas))
    out = {
        "mode": "day", "code": code, "name": name,
        "dates": [str(x)[:10] for x in df["date"]],
        "anchor_idx": len(df) - 1,
        "match_date": date,
        "mas": list(mas),
        "open": _num_list(df["open"]), "high": _num_list(df["high"]),
        "low": _num_list(df["low"]), "close": _num_list(df["close"]),
        "volume": _num_list(df["volume"], 0),
    }
    for w in mas:
        out[f"ma{w}"] = _num_list(df[f"ma{w}"])
    return out


def _intra_min_payload(code: str) -> dict:
    """五分钟历史K线（只读查看用，不做揭示）。"""
    df = data.fetch_kline_min(code, 5, extend_hist=True)
    if df is None or df.empty:
        raise RuntimeError("没有5分钟数据（分钟数据可后续导入）")
    df = df.tail(2400)
    dates = [str(x)[:16] for x in df["date"]]
    return {
        "mode": "min5", "code": code,
        "dates": dates,
        "anchor_idx": len(df) - 1,
        "open": _num_list(df["open"]), "high": _num_list(df["high"]),
        "low": _num_list(df["low"]), "close": _num_list(df["close"]),
        "volume": _num_list(df["volume"], 0),
    }


def _load_plans_file() -> dict:
    global _plans_cache
    with _plans_lock:
        if _plans_cache is not None:
            return _plans_cache
    try:
        with open(PLANS_FILE, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:  # noqa: BLE001
        d = {}
    if not isinstance(d, dict):
        d = {}
    out = _default_plans()
    for k in out:
        if isinstance(d.get(k), dict):
            out[k] = d[k]
    with _plans_lock:
        _plans_cache = out
    return out


def _save_plans_file(d: dict):
    global _plans_cache
    clean = _default_plans()
    for k in clean:
        if isinstance(d.get(k), dict):
            clean[k] = d[k]
    with _plans_lock:
        _plans_cache = clean
    try:
        with open(PLANS_FILE, "w", encoding="utf-8") as f:
            json.dump(clean, f, ensure_ascii=False, indent=2)
    except Exception:  # noqa: BLE001
        pass


def _plan_fields(raw: dict, fields: tuple[str, ...]) -> dict:
    return {k: str(raw.get(k) or "").strip() for k in fields}


def _plan_key(folder: str, code: str) -> str:
    return f"{folder or DEFAULT_FAV_FOLDER}::{code}"


def _stock_plan_default(folder_plan: dict) -> dict:
    fp = folder_plan or {}
    return {
        "stock_trend": str(fp.get("selection_standard") or ""),
        "buy": str(fp.get("buy") or ""),
        "stop_loss": str(fp.get("stop_loss") or ""),
        "take_profit": str(fp.get("take_profit") or ""),
        "follow_response": str(fp.get("follow_response") or ""),
        "market_trend": str(fp.get("market_trend") or ""),
        "sector_trend": str(fp.get("sector_trend") or ""),
    }


def _plan_text(title: str, plan: dict, labels: dict[str, str]) -> str:
    lines = [title]
    for k, label in labels.items():
        v = str(plan.get(k) or "").strip()
        lines.append(f"{label}：{v or '（未填写）'}")
    return "\n".join(lines)


def _folder_plan_text(folder: str) -> str:
    if not folder:
        return ""
    plan = (_load_plans_file()["folder_plans"].get(folder) or {})
    if not any(str(plan.get(k) or "").strip() for k in FOLDER_PLAN_FIELDS):
        return ""
    return _plan_text(f"收藏夹「{folder}」操作系统", plan, FOLDER_PLAN_LABELS)


def _stock_plan_text(folder: str, code: str, name: str = "") -> str:
    if not folder or not code:
        return ""
    plans = _load_plans_file()
    stored = plans["stock_plans"].get(_plan_key(folder, code))
    if isinstance(stored, dict) and any(
            str(stored.get(k) or "").strip() for k in STOCK_PLAN_FIELDS):
        plan = stored
    else:
        fp = plans["folder_plans"].get(folder) or {}
        plan = _stock_plan_default(fp)
    if not any(str(plan.get(k) or "").strip() for k in STOCK_PLAN_FIELDS):
        return ""
    title = f"个股操作（{name or code} {code}）"
    return _plan_text(title, plan, STOCK_PLAN_LABELS)


def _plan_context_for_samples(samples: list[dict]) -> str:
    """统计时把样本涉及的操作系统/个股操作附给 AI。"""
    seen_folders: set[str] = set()
    parts: list[str] = []
    for s in samples:
        folder = str(s.get("folder") or "").strip()
        if folder and folder not in seen_folders:
            seen_folders.add(folder)
            txt = _folder_plan_text(folder)
            if txt:
                parts.append(txt)
        if folder:
            txt = _stock_plan_text(folder, str(s.get("code") or ""),
                                   str(s.get("name") or ""))
            if txt:
                parts.append(txt)
    return "\n\n".join(parts)


def _ai_conf() -> dict:
    d = _load_settings()
    raw = d.get("ai") if isinstance(d.get("ai"), dict) else {}
    conf = dict(DEFAULT_AI)
    for k in conf:
        if str(raw.get(k) or "").strip():
            conf[k] = str(raw[k]).strip()
    return conf


def _save_ai_conf(conf: dict):
    d = _load_settings()
    old = d.get("ai") if isinstance(d.get("ai"), dict) else {}
    merged = dict(DEFAULT_AI)
    merged.update({k: str(conf.get(k) or "") for k in DEFAULT_AI})
    if not merged["key"]:
        merged["key"] = str(old.get("key") or "")
    d["ai"] = merged
    _save_settings(d)


def _appearance() -> dict:
    d = _load_settings()
    raw = d.get("appearance") if isinstance(d.get("appearance"), dict) else {}
    app = dict(DEFAULT_APP)
    for k, v in raw.items():
        if k in app:
            app[k] = v
    app["theme"] = app["theme"] if app.get("theme") in THEME_KEYS else "dark"
    app["density"] = (app["density"] if app.get("density") in DENSITY_KEYS
                      else "normal")
    try:
        periods = [int(p) for p in (app.get("ma_periods") or [])
                   if int(p) > 0]
    except (TypeError, ValueError):
        periods = []
    # 老配置只有 5/10/20/30 时，自动补上均线半年线(120)和年线(250)
    if periods == [5, 10, 20, 30]:
        periods = periods + [120, 250]
    app["ma_periods"] = periods[:6] or list(DEFAULT_APP["ma_periods"])
    colors = [str(c) for c in (app.get("ma_colors") or [])]
    if len(colors) != len(app["ma_periods"]):
        colors = list(DEFAULT_APP["ma_colors"])[:len(app["ma_periods"])]
        while len(colors) < len(app["ma_periods"]):
            colors.append("#9aa4b2")
    app["ma_colors"] = colors
    try:
        app["ma_width"] = min(5.0, max(0.5, float(app.get("ma_width", 1.2))))
    except (TypeError, ValueError):
        app["ma_width"] = 1.2
    try:
        app["font_size"] = min(24, max(10, int(app.get("font_size", 15))))
    except (TypeError, ValueError):
        app["font_size"] = 15
    return app


def _criteria_data() -> dict:
    d = _load_settings()
    tags = d.get("criteria_tags") if isinstance(d.get("criteria_tags"),
                                                 dict) else {}
    return {"tags": {str(k): str(v) for k, v in tags.items()},
            "current": str(d.get("criteria_current") or "")}


# ---------------------------------------------------------------- 筛选任务

class ScreenJob:
    """与电脑版 ScreenerThread 相同的逐股逐日匹配流程，去掉 Qt 依赖。"""

    def __init__(self, pool_spec: dict, start: str, end: str,
                 pattern: CompiledPattern, force: bool = False):
        self.id = uuid.uuid4().hex
        self.pool_spec = pool_spec
        self.start_date = start
        self.end = end
        self.pattern = pattern
        self.force = force
        self.lock = threading.Lock()
        self.status_text = "正在获取股票池…"
        self.total = 0
        self.done = 0
        self.matches: list[dict] = []
        self.running = True
        self.error = ""
        self.note = ""
        self._stop = False
        self.created = time.time()
        self.last_seen = time.time()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def stop(self):
        self._stop = True

    def snapshot(self, since: int = 0) -> dict:
        self.last_seen = time.time()
        with self.lock:
            return {
                "job": self.id,
                "status": self.status_text,
                "total": self.total,
                "done": self.done,
                "running": self.running,
                "error": self.error,
                "note": self.note,
                "matches": self.matches[max(0, since):],
            }

    def _set(self, **kw):
        with self.lock:
            for k, v in kw.items():
                setattr(self, k, v)

    def _resolve_pool(self) -> list:
        if self.pool_spec.get("mode") == "custom":
            codes = self.pool_spec.get("codes") or []
            names = data.fetch_names(codes)
            return [{"code": c, "name": names.get(c, c)} for c in codes]
        if self.pool_spec.get("mode") == "all":
            return data.filter_universe(data.fetch_all_ashare(),
                                        self.pool_spec.get("exclude") or {})
        return data.fetch_stock_list(int(self.pool_spec.get("n", 300)))

    def _fetch(self, stock: dict, beg: str, end: str, ensure_today: bool):
        with _fetch_slot:
            df = data.fetch_kline(stock["code"], beg, end, force=self.force)
        if ensure_today:
            df = data.ensure_today_bar(df, stock["code"], self.end)
        return stock, data.add_ma(df)

    def _run(self):
        try:
            self._run_inner()
        except Exception as e:  # noqa: BLE001
            self._set(error=str(e), running=False, status_text="筛选失败")
        finally:
            if self.running:
                self._set(running=False)

    def _run_inner(self):
        stocks = self._resolve_pool()
        if (self.pool_spec.get("mode") == "all"
                and getattr(data, "last_universe_stale", False)):
            self._set(status_text="网络异常，已改用上次缓存的股票列表（可能不是最新）")
        if not stocks:
            self._set(error="股票池为空", running=False, status_text="筛选失败")
            return
        total = len(stocks)
        self._set(total=total)
        beg = data.default_beg_for(self.start_date, self.pattern.lookback_bars())
        today = datetime.now().strftime("%Y-%m-%d")
        is_today = self.end >= today
        fetch_end = (datetime.now() if is_today
                     else datetime.strptime(self.end, "%Y-%m-%d")
                     ).strftime("%Y%m%d")
        self._set(status_text=f"开始筛选 {total} 只股票（数据起始 {beg}）…")

        pool = ThreadPoolExecutor(max_workers=FETCH_WORKERS)
        try:
            futures = {pool.submit(self._fetch, s, beg, fetch_end,
                                   is_today): s for s in stocks}
            fail = fallback = no_today = 0
            for fut in as_completed(futures):
                if self._stop:
                    break
                if time.time() - self.created > JOB_MAX_SECONDS:
                    self._stop = True
                    self._set(status_text="筛选超时，已自动停止")
                    break
                stock = futures[fut]
                try:
                    _s, df = fut.result()
                except Exception:  # noqa: BLE001
                    fail += 1
                    with self.lock:
                        self.done += 1
                        self.status_text = f"{stock['name']}（K线取数失败，已跳过）"
                    continue
                if df.attrs.get("source") != "eastmoney":
                    fallback += 1
                with self.lock:
                    self.done += 1
                    self.status_text = f"筛选中：{stock['name']}"
                if df.empty:
                    continue
                arrays = df_to_arrays(df)
                pos = date_positions(arrays["dates"])
                if is_today and self.end not in pos:
                    no_today += 1
                for d in trading_days_in_range(arrays["dates"],
                                               self.start_date, self.end):
                    if self._stop:
                        break
                    hit = match_at(arrays, pos, d, self.pattern)
                    if hit:
                        with self.lock:
                            self.matches.append({"code": stock["code"],
                                                 "name": stock["name"],
                                                 "date": d})
                            count = len(self.matches)
                        if count >= MAX_MATCHES:
                            self._stop = True
                            self._set(status_text=f"已达上限 {MAX_MATCHES} 条，提前结束")
                            break
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
        if self._stop:
            with self.lock:
                if len(self.matches) < MAX_MATCHES:
                    self.status_text = "已停止"
                self.running = False
        else:
            notes = []
            if is_today and data.market_is_open():
                notes.append("当日未收盘，命中为盘中数据，收盘后可能变化")
            if no_today:
                notes.append(f"{no_today} 只缺少当日K线")
            if fallback:
                notes.append(f"{fallback} 只使用备用源")
            if fail:
                notes.append(f"{fail} 只取数失败已跳过")
            note = ("（" + "，".join(notes) + "）") if notes else ""
            with self.lock:
                self.note = note
                self.status_text = "筛选完成" + note
                self.running = False


_jobs: dict[str, ScreenJob] = {}
_jobs_lock = threading.Lock()
_watchdog_started = False


def _running_job() -> ScreenJob | None:
    with _jobs_lock:
        for j in _jobs.values():
            if j.running:
                return j
    return None


def _register_job(job: ScreenJob) -> ScreenJob | None:
    with _jobs_lock:
        for other in _jobs.values():
            if other.running:
                return None
        _jobs[job.id] = job
        if len(_jobs) > 8:
            finished = [j for j in _jobs.values() if not j.running]
            for j in finished[:len(_jobs) - 8]:
                _jobs.pop(j.id, None)
    _ensure_watchdog()
    job.thread.start()
    return job


def _ensure_watchdog():
    global _watchdog_started
    with _jobs_lock:
        if _watchdog_started:
            return
        _watchdog_started = True
    threading.Thread(target=_watchdog, daemon=True).start()


def _watchdog():
    """清理没人查看的遗留任务，防止旧任务一直占用线程和带宽。"""
    while True:
        time.sleep(30)
        now = time.time()
        with _jobs_lock:
            jobs = list(_jobs.values())
        for j in jobs:
            if not j.running:
                continue
            if now - j.last_seen > JOB_IDLE_STOP or now - j.created > JOB_MAX_SECONDS:
                j.stop()
                with j.lock:
                    j.status_text = "长时间无操作，已自动停止"


def _get_job(job_id: str) -> ScreenJob | None:
    with _jobs_lock:
        return _jobs.get(job_id)


# ---------------------------------------------------------------- AI 统计

def _stats_bars_for(sample: dict) -> dict | None:
    """采集单只样本命中日前后的日K，返回紧凑 dict；失败返回 None。"""
    code = str(sample.get("code", "")).strip()
    name = str(sample.get("name", "")).strip()
    date = str(sample.get("date", "")).strip()
    if not code or not date:
        return None
    try:
        hit = datetime.strptime(date, "%Y-%m-%d")
    except ValueError:
        return None
    beg = (hit - timedelta(days=45)).strftime("%Y%m%d")
    end = datetime.now().strftime("%Y%m%d")
    try:
        with _fetch_slot:
            df = data.fetch_kline(code, beg, end)
    except Exception:  # noqa: BLE001
        return None
    if df is None or df.empty:
        return None
    dates = [str(x)[:10] for x in df["date"]]
    idx = -1
    for i, d in enumerate(dates):
        if d == date:
            idx = i
            break
    if idx < 0:
        for i in range(len(dates) - 1, -1, -1):
            if dates[i] <= date:
                idx = i
                break
    if idx < 0:
        return None
    cols = list(df.columns)

    def num(row, k):
        if k not in cols:
            return None
        try:
            f = float(row[k])
        except (TypeError, ValueError):
            return None
        if f != f:  # NaN
            return None
        return f

    s = max(0, idx - STATS_PRE_BARS)
    e = min(len(df), idx + STATS_FWD_BARS + 1)
    bars = []
    for i in range(s, e):
        row = df.iloc[i]
        vol = num(row, "volume")
        bars.append({
            "d": dates[i],
            "o": round(num(row, "open"), 3) if num(row, "open") is not None else None,
            "h": round(num(row, "high"), 3) if num(row, "high") is not None else None,
            "l": round(num(row, "low"), 3) if num(row, "low") is not None else None,
            "c": round(num(row, "close"), 3) if num(row, "close") is not None else None,
            "v": round(vol / 10000.0, 1) if vol is not None else None,
            "pct": round(num(row, "pct"), 2) if num(row, "pct") is not None else None,
        })
    return {"code": code, "name": name, "date": date, "bars": bars}


class StatsJob:
    """AI 统计后台任务：organize=整理要求，run=采集样本并生成结论。"""

    def __init__(self, mode: str, requirement: str, samples: list,
                 organized: str = "", plan_context: str = ""):
        self.id = uuid.uuid4().hex
        self.mode = mode
        self.requirement = requirement
        self.samples = [s for s in samples if isinstance(s, dict)]
        self.organized = organized
        self.plan_context = str(plan_context or "").strip()
        self.lock = threading.Lock()
        self.status = "准备中…"
        self.total = 0
        self.done = 0
        self.running = True
        self.text = ""
        self.error = ""
        self.thread = threading.Thread(target=self._run, daemon=True)

    def snapshot(self) -> dict:
        with self.lock:
            return {"job": self.id, "mode": self.mode, "status": self.status,
                    "total": self.total, "done": self.done,
                    "running": self.running, "text": self.text,
                    "error": self.error}

    def _set(self, **kw):
        with self.lock:
            for k, v in kw.items():
                setattr(self, k, v)

    def _overview(self) -> str:
        n = len(self.samples)
        if not n:
            return "样本为空"
        dates = sorted({str(s.get("date", "")) for s in self.samples
                        if s.get("date")})
        names = [f"{s.get('name') or s.get('code')}({s.get('date')})"
                 for s in self.samples[:30]]
        lines = [f"样本数：{n}"]
        if dates:
            lines.append(f"命中日范围：{dates[0]} ~ {dates[-1]}")
        lines.append("前 30 只：" + "、".join(names))
        if n > 30:
            lines.append(f"（其余 {n - 30} 只略）")
        return "\n".join(lines)

    def _run(self):
        conf = _ai_conf()
        try:
            if not conf["key"]:
                raise RuntimeError("请先在设置里填写 AI API Key")
            if self.mode == "organize":
                if not self.requirement.strip():
                    raise RuntimeError("请先填写统计要求")
                self._set(status="AI 正在整理统计要求…")
                overview = self._overview()
                if self.plan_context:
                    overview += "\n\n相关操作系统/个股操作：\n" + self.plan_context
                txt = ai.organize_stats_requirement(
                    conf["key"], self.requirement, overview,
                    model=conf["model"], base_url=conf["base_url"],
                    timeout=60.0)
                self._set(text=txt, status="整理完成", running=False)
                return
            samples = self.samples[:STATS_MAX_SAMPLES]
            truncated = len(self.samples) > STATS_MAX_SAMPLES
            total = len(samples)
            self._set(total=total, status="正在采集样本K线…")
            rows = []
            done = 0
            pool = ThreadPoolExecutor(max_workers=4)
            futures = {pool.submit(_stats_bars_for, s): s for s in samples}
            for fut in as_completed(futures):
                done += 1
                s = futures[fut]
                try:
                    r = fut.result()
                except Exception:  # noqa: BLE001
                    r = None
                if r:
                    rows.append(r)
                self._set(done=done, status=(
                    f"采集样本 {done}/{total}："
                    f"{s.get('name') or s.get('code') or ''}"))
            pool.shutdown(wait=False, cancel_futures=True)
            if not rows:
                raise RuntimeError("未能获取到样本K线数据，请检查网络或换个样本来源")
            note = ""
            if truncated:
                note = (f"样本共 {len(self.samples)} 只，为控制单次统计用量，"
                        f"已取前 {STATS_MAX_SAMPLES} 只参与统计。")
            if self.plan_context:
                note = (note + "\n\n" if note else "") + (
                    "相关操作系统/个股操作：\n" + self.plan_context)
            data_json = json.dumps(rows, ensure_ascii=False,
                                   separators=(",", ":"))
            req = self.organized.strip() or self.requirement.strip()
            self._set(status="AI 正在统计并生成结论…")
            txt = ai.run_statistics(conf["key"], req, data_json, note=note,
                                    model=conf["model"],
                                    base_url=conf["base_url"], timeout=180.0)
            self._set(text=txt, status="统计完成", running=False)
        except Exception as e:  # noqa: BLE001
            self._set(error=str(e), status="统计失败", running=False)


_stats_jobs: dict[str, StatsJob] = {}
_stats_lock = threading.Lock()


def _register_stats_job(job: StatsJob) -> StatsJob:
    with _stats_lock:
        _stats_jobs[job.id] = job
        if len(_stats_jobs) > 8:
            finished = [j for j in _stats_jobs.values() if not j.running]
            for j in finished[:len(_stats_jobs) - 8]:
                _stats_jobs.pop(j.id, None)
    job.thread.start()
    return job


def _get_stats_job(job_id: str) -> StatsJob | None:
    with _stats_lock:
        return _stats_jobs.get(job_id)


# ---------------------------------------------------------------- 数据序列化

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


_overlay_cache: dict[str, object] = {}
_overlay_lock = threading.Lock()


def _fetch_secid_kline_em(code: str, secid: str, beg: str, end: str):
    """指数/板块日K：直连东财，避开备用源对指数代码的误判。"""
    params = {
        "secid": secid,
        "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
        "klt": 101, "fqt": 1, "beg": beg, "end": end, "lmt": 10000,
    }
    for attempt in range(2):
        for host in data._HIS_HOSTS:
            try:
                payload = data._get_json(
                    f"https://{host}/api/qt/stock/kline/get", params,
                    timeout=10)
            except Exception:  # noqa: BLE001
                continue
            klines = ((payload.get("data") or {}).get("klines")) or []
            if not klines:
                continue
            df = pd.DataFrame([k.split(",") for k in klines],
                              columns=data.KLINE_FIELDS)
            for col in data.KLINE_FIELDS[1:]:
                df[col] = pd.to_numeric(df[col], errors="coerce")
            df = df.dropna(subset=["open", "close", "high", "low"]
                           ).reset_index(drop=True)
            if not df.empty:
                df.attrs["source"] = "eastmoney"
                return df
        if attempt == 0:
            time.sleep(0.4)
    return None


def _fetch_secid_kline_sina(code: str, secid: str):
    """指数日K备用源：新浪 scale=240（约近4年），东财限流时兜底。"""
    parts = secid.split(".")
    if len(parts) != 2 or parts[0] not in ("0", "1"):
        return None
    symbol = ("sh" if parts[0] == "1" else "sz") + parts[1]
    params = {"symbol": symbol, "scale": 240, "ma": "no", "datalen": "1023"}
    try:
        text = data._session().get(data._SINA_MIN_URL, params=params,
                                   headers=data._HEADERS,
                                   timeout=(5, 12)).text
        rows = json.loads(text)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(rows, list) or not rows:
        return None
    out = []
    for r in rows:
        try:
            day = str(r.get("day", ""))[:10]
            if len(day) != 10:
                continue
            out.append({"date": day,
                        "open": float(r.get("open", 0)),
                        "close": float(r.get("close", 0)),
                        "high": float(r.get("high", 0)),
                        "low": float(r.get("low", 0)),
                        "volume": float(r.get("volume", 0))})
        except (TypeError, ValueError):
            continue
    if not out:
        return None
    df = pd.DataFrame(out)
    df["amount"] = float("nan")
    df.attrs["source"] = "sina"
    return df.reset_index(drop=True)


def _overlay_disk_path(secid: str) -> str:
    return os.path.join(data.CACHE_DIR,
                        "overlay_" + secid.replace(".", "_") + ".pkl")


_TX_KLINE_URL = "https://web.ifzq.gtimg.cn/appstock/app/kline/kline"


def _fetch_secid_kline_tencent(secid: str, years):
    """指数日K备用源：腾讯按年取，可覆盖 2004 年以来全部历史。"""
    parts = secid.split(".")
    if len(parts) != 2 or parts[0] not in ("0", "1"):
        return None
    symbol = ("sh" if parts[0] == "1" else "sz") + parts[1]
    this_year = datetime.now().year
    rows = []
    for year in sorted({int(y) for y in years}):
        if year < 2004 or year > this_year:
            continue
        params = {"param": f"{symbol},day,{year}-01-01,{year}-12-31,640"}
        try:
            p = data._get_json(_TX_KLINE_URL, params, timeout=12)
        except Exception:  # noqa: BLE001
            continue
        node = (p.get("data") or {}).get(symbol) or {}
        arr = node.get("day") or node.get("qfqday") or []
        for it in arr:
            try:
                rows.append({"date": str(it[0])[:10],
                             "open": float(it[1]), "close": float(it[2]),
                             "high": float(it[3]), "low": float(it[4]),
                             "volume": float(it[5]) if len(it) > 5 else 0.0})
            except (TypeError, ValueError, IndexError):
                continue
    if not rows:
        return None
    df = pd.DataFrame(rows)
    df["amount"] = float("nan")
    df.attrs["source"] = "tencent"
    return (df.drop_duplicates(subset=["date"]).sort_values("date")
            .reset_index(drop=True))


def _fetch_secid_kline(code: str, secid: str, beg: str, end: str):
    """指数日K：东财 → 腾讯（全历史）→ 新浪（近4年）→ 磁盘旧缓存。

    东财经常对服务器 IP 限流断连，所以叠加必须有备用源和缓存。
    """
    path = _overlay_disk_path(secid)
    cached = None
    try:
        if os.path.exists(path):
            with open(path, "rb") as f:
                cached = pickle.load(f)
    except Exception:  # noqa: BLE001
        cached = None
    try:
        need_beg = int(str(beg)[:4])
    except (TypeError, ValueError):
        need_beg = 2004
    try:
        need_end = int(str(end)[:4])
    except (TypeError, ValueError):
        need_end = datetime.now().year
    if cached is not None and not cached.empty:
        c0 = str(cached["date"].iloc[0])[:10]
        c1 = str(cached["date"].iloc[-1])[:10]
        fresh = c1 >= (datetime.now() - timedelta(days=4)).strftime("%Y-%m-%d")
        if fresh and c0[:4] <= str(need_beg) and c1[:4] >= str(need_end):
            return cached
    df = _fetch_secid_kline_em(code, secid, beg, end)
    if df is None or df.empty:
        # 只补「本地缓存还缺的年份」，避免每次全量重拉
        have = set()
        end_day = str(end) if len(str(end)) == 8 else ""
        if end_day:
            end_day = f"{end_day[:4]}-{end_day[4:6]}-{end_day[6:8]}"
        if cached is not None and not cached.empty:
            have = {int(str(x)[:4]) for x in cached["date"]}
            # 当年数据可能还没更新到最新一日，强制重取当年
            if end_day and str(cached["date"].iloc[-1])[:10] < end_day:
                have.discard(need_end)
        missing = [y for y in range(need_beg, need_end + 1) if y not in have]
        df = _fetch_secid_kline_tencent(secid, missing) if missing else None
    if df is None or df.empty:
        df = _fetch_secid_kline_sina(code, secid)
    if df is not None and not df.empty:
        if cached is not None and not cached.empty:
            df = (pd.concat([cached, df], ignore_index=True, sort=False)
                  .drop_duplicates(subset=["date"], keep="last")
                  .sort_values("date").reset_index(drop=True))
        try:
            with open(path, "wb") as f:
                pickle.dump(df, f)
        except Exception:  # noqa: BLE001
            pass
        return df
    return cached   # 联网全失败：用旧缓存，叠加仍可用


def _parse_mas(raw: str) -> list[int]:
    out = []
    for part in (raw or "").split(","):
        part = part.strip()
        if not part.isdigit():
            continue
        p = int(part)
        if 0 < p <= 240 and p not in out:
            out.append(p)
    return out[:6] or [5, 10, 20, 30]


def _overlay_payload(spec: dict, dates: list[str]) -> dict | None:
    """按日期截取叠加品种的蜡烛，只下发主图范围内的数据。"""
    secid = str(spec.get("secid") or "").strip()
    code = str(spec.get("code") or "").strip()
    name = str(spec.get("name") or "").strip() or code
    kind = str(spec.get("kind") or "index")
    if not secid or not code:
        return None
    beg = str(dates[0]).replace("-", "") if dates else "19900101"
    end = str(dates[-1]).replace("-", "") if dates else datetime.now().strftime("%Y%m%d")
    with _overlay_lock:
        df = _overlay_cache.get(secid)
    if df is not None and not df.empty and dates:
        c0 = str(df["date"].iloc[0])[:10]
        c1 = str(df["date"].iloc[-1])[:10]
        if c0 > str(dates[0])[:10] or c1 < str(dates[-1])[:10]:
            df = None
    if df is None:
        df = _fetch_secid_kline(code, secid, beg, end)
        if df is None or df.empty:
            return None
        with _overlay_lock:
            _overlay_cache[secid] = df
    want = set(dates)
    bars = {}
    for d, o, h, l, c in zip(df["date"], df["open"], df["high"],
                             df["low"], df["close"]):
        day = str(d)[:10]
        if day not in want:
            continue
        try:
            bars[day] = [round(float(o), 3), round(float(h), 3),
                         round(float(l), 3), round(float(c), 3)]
        except (TypeError, ValueError):
            continue
    if not bars:
        return None
    return {"code": code, "name": name, "kind": kind, "bars": bars}


def _fetch_kline_for_view(code: str, date: str) -> pd.DataFrame:
    """优先拉取命中日附近一段日K，未命中时再回退到全量历史。"""
    now = datetime.now()
    try:
        ref = datetime.strptime(date, "%Y-%m-%d")
    except ValueError:
        ref = now
    beg = (ref - timedelta(days=KLINE_LOOKBACK_DAYS)).strftime("%Y%m%d")
    # 看历史命中日时只取到命中日后 90 天，避免每次都把 10 年数据拉一遍
    end_dt = now if (now - ref).days <= 130 else ref + timedelta(days=90)
    end = end_dt.strftime("%Y%m%d")
    df = data.fetch_kline(code, beg, end)
    if df is None or df.empty:
        df = data.fetch_kline(code, "19900101", end)
    else:
        dates = [str(x)[:10] for x in df["date"]]
        if date not in dates and not any(d <= date for d in dates):
            full = data.fetch_kline(code, "19900101", end)
            if full is not None and not full.empty:
                df = full
    if df is None or df.empty:
        # 命中日早于上市日：退回该股全部历史，至少能看图
        df = data.fetch_kline(code, "19900101", now.strftime("%Y%m%d"))
    return data.ensure_today_bar(df, code, end)


_PAYLOAD_CACHE: dict = {}
_PAYLOAD_LOCK = threading.Lock()


def _kline_payload(code: str, name: str, date: str,
                   mas: list[int] | None = None,
                   overlay: dict | None = None) -> dict:
    mas = mas or [5, 10, 20, 30]
    key = (code, name, date, tuple(mas), (overlay or {}).get("secid", ""))
    now_ts = time.time()
    with _PAYLOAD_LOCK:
        hit = _PAYLOAD_CACHE.get(key)
        if hit and hit[0] > now_ts:
            return hit[1]
    df = _fetch_kline_for_view(code, date)
    if df is None or df.empty:
        raise RuntimeError("没有取到K线数据")
    df = data.add_ma(df, windows=tuple(mas))
    dates = [str(x)[:10] for x in df["date"]]
    if date in dates:
        match_idx = dates.index(date)
    else:
        match_idx = len(dates) - 1
        for i in range(len(dates) - 1, -1, -1):
            if dates[i] <= date:
                match_idx = i
                break
    start = max(0, match_idx - PRE_BARS)
    d = df.iloc[start:].reset_index(drop=True)
    dates = dates[start:]
    out = {
        "code": code,
        "name": name,
        "dates": dates,
        "match_idx": match_idx - start,
        "reveal_end": min(len(dates) - 1,
                          match_idx - start + REVEAL_AFTER_BARS),
        "reveal_after": REVEAL_AFTER_BARS,
        "match_date": date,
        "source": str(df.attrs.get("source") or ""),
        "mas": list(mas),
        "open": _num_list(d["open"]),
        "high": _num_list(d["high"]),
        "low": _num_list(d["low"]),
        "close": _num_list(d["close"]),
        "volume": _num_list(d["volume"], 0),
        "pct": _num_list(d["pct"], 2) if "pct" in d.columns else [],
        "turnover": _num_list(d["turnover"], 2) if "turnover" in d.columns else [],
    }
    for w in mas:
        out[f"ma{w}"] = _num_list(d[f"ma{w}"])
    if overlay:
        ov = _overlay_payload(overlay, dates)
        if ov:
            out["overlay"] = ov
        else:
            out["overlay_error"] = overlay.get("name") or overlay.get("code")
    ttl = 120 if date >= datetime.now().strftime("%Y-%m-%d") else 1800
    with _PAYLOAD_LOCK:
        if len(_PAYLOAD_CACHE) > 80:
            _PAYLOAD_CACHE.clear()
        _PAYLOAD_CACHE[key] = (now_ts + ttl, out)
    return out


def _prev_close(code: str, date: str) -> float | None:
    if not date:
        return None
    try:
        ref = datetime.strptime(date, "%Y-%m-%d")
    except ValueError:
        return None
    beg = (ref - timedelta(days=45)).strftime("%Y%m%d")
    end = (ref + timedelta(days=3)).strftime("%Y%m%d")
    try:
        df = data.fetch_kline(code, beg, end)
    except Exception:  # noqa: BLE001
        return None
    if df is None or df.empty:
        return None
    dates = [str(x)[:10] for x in df["date"]]
    idx = -1
    for i, d in enumerate(dates):
        if d == date:
            idx = i
            break
    if idx < 0:
        for i in range(len(dates) - 1, -1, -1):
            if dates[i] <= date:
                idx = i
                break
    if idx <= 0:
        return None
    try:
        return float(df.iloc[idx - 1]["close"])
    except (TypeError, ValueError, IndexError):
        return None


def _min_payload(code: str, name: str, klt: int, date: str) -> dict:
    """分钟K：klt=1/5；date 非空时右缘对齐该日最后一根。"""
    now = datetime.now()
    beg = now - timedelta(days=14 if klt == 1 else 120)
    end = now
    if date:
        try:
            ref = datetime.strptime(date, "%Y-%m-%d")
        except ValueError:
            ref = now
        beg = min(beg, ref - timedelta(days=60))
        end = max(end, ref + timedelta(days=3))
    try:
        df = data.fetch_kline_min(
            code, klt, beg.strftime("%Y-%m-%d 09:00:00"),
            end.strftime("%Y-%m-%d 15:30:00"), extend_hist=(klt >= 5))
    except Exception:  # noqa: BLE001
        df = None
    mode = f"min{klt}"
    note = ""
    if df is None or df.empty:
        if klt == 1:
            df = data.fetch_kline_min(
                code, 5, beg.strftime("%Y-%m-%d 09:00:00"),
                end.strftime("%Y-%m-%d 15:30:00"), extend_hist=True)
            mode = "min5"
            note = "1分钟数据不可用，已显示5分钟K线"
        if df is None or df.empty:
            raise RuntimeError("分钟数据暂不可用")
    dates = [str(x)[:16] for x in df["date"]]
    anchor = len(dates) - 1
    if date:
        for i in range(len(dates) - 1, -1, -1):
            if dates[i][:10] <= date:
                anchor = i
                break
    if date and dates and dates[0][:10] > date:
        note = f"接口仅提供近期分钟数据，{date} 无数据，已显示最近区间"
    out = {
        "mode": mode,
        "code": code,
        "name": name,
        "klt": 5 if mode == "min5" else 1,
        "dates": dates,
        "anchor_idx": anchor,
        "match_date": date,
        "note": note,
        "open": _num_list(df["open"]),
        "high": _num_list(df["high"]),
        "low": _num_list(df["low"]),
        "close": _num_list(df["close"]),
        "volume": _num_list(df["volume"], 0),
    }
    if "amount" in df.columns:
        out["amount"] = _num_list(df["amount"], 0)
    return out


def _trend_payload(code: str, name: str, date: str) -> dict:
    """分时：单日价格线 + 均价线 + 昨收。"""
    day = date or datetime.now().strftime("%Y-%m-%d")
    beg = f"{day} 09:00:00"
    end = f"{day} 15:30:00"
    df = None
    for klt in (1, 5):
        try:
            df = data.fetch_kline_min(code, klt, beg, end)
        except Exception:  # noqa: BLE001
            df = None
        if df is not None and not df.empty:
            break
    if df is None or df.empty:
        raise RuntimeError("分时数据暂不可用")
    dates = [str(x)[:16] for x in df["date"]]
    note = ""
    if dates and dates[0][:10] != day:
        note = f"{day} 分时数据不可用，已显示 {dates[0][:10]} 的分时"
    closes = [float(v) if v == v else None for v in df["close"]]
    vols = [float(v) if v == v else 0.0 for v in df["volume"]]
    avg, cum_v, cum_pv = [], 0.0, 0.0
    for c, v in zip(closes, vols):
        if c is None:
            avg.append(None)
            continue
        cum_v += v or 0.0
        cum_pv += c * (v or 0.0)
        avg.append(round(cum_pv / cum_v, 3) if cum_v > 0 else c)
    return {
        "mode": "trend",
        "code": code,
        "name": name,
        "dates": dates,
        "close": _num_list(closes),
        "avg": avg,
        "volume": _num_list(vols, 0),
        "prev_close": _prev_close(code, day),
        "trend_date": day,
        "note": note,
    }


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "KLinePickerWeb"
    protocol_version = "HTTP/1.1"

    # ---- 基础输出 ----
    def _send(self, code: int, body: bytes, ctype: str,
              extra_headers: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; "
            "style-src 'self'; script-src 'self'; connect-src 'self'")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj, code: int = 200, headers: dict | None = None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send(code, body, "application/json; charset=utf-8", headers)

    def _err(self, code: int, msg: str):
        self._json({"error": msg}, code)

    def log_message(self, fmt, *args):  # 静默访问日志，避免刷屏
        pass

    # ---- 鉴权 ----
    def _cookie(self, key: str) -> str:
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            k, _, v = part.strip().partition("=")
            if k == key:
                return v
        return ""

    def _need_auth(self) -> bool:
        if _token_ok(self._cookie(COOKIE_NAME)):
            return False
        self._err(HTTPStatus.UNAUTHORIZED, "请先登录")
        return True

    def _client_ip(self) -> str:
        return str(self.client_address[0])

    def _login_blocked(self) -> float:
        fails, until = _login_fails.get(self._client_ip(), (0, 0.0))
        return max(0.0, until - time.time())

    # ---- 路由 ----
    def do_GET(self):  # noqa: N802
        url = urlparse(self.path)
        path = url.path
        if path in ("/", "/index.html"):
            return self._static("index.html")
        if path.startswith("/static/"):
            return self._static(path[len("/static/"):])
        if path == "/sw.js":
            return self._static("sw.js", {"Service-Worker-Allowed": "/"})
        if path == "/manifest.webmanifest":
            return self._static("manifest.webmanifest")
        if path == "/api/meta":
            if self._need_auth():
                return
            folders, _items = _read_fav_data()
            return self._json({
                "today": datetime.now().strftime("%Y-%m-%d"),
                "presets": _load_patterns_file(),
                "folders": folders,
                "reveal_after": REVEAL_AFTER_BARS,
                "appearance": _appearance(),
                "ai": _ai_conf(),
                "criteria": _criteria_data(),
                "indices": [{"code": c, "name": n, "secid": s}
                            for c, n, s in INDEX_LIST],
                "ratings": _read_ratings(),
                "grades": _read_grades(),
                "folder_grades": _read_folder_grades(),
                "stats_max": STATS_MAX_SAMPLES,
            })
        if self._need_auth():
            return
        q = parse_qs(url.query)
        if path == "/api/rules":
            return self._json(_read_rules())
        if path == "/api/screen":
            job = _get_job((q.get("job") or [""])[0])
            if job is None:
                return self._err(404, "任务不存在或已过期")
            try:
                since = int((q.get("since") or ["0"])[0])
            except ValueError:
                since = 0
            return self._json(job.snapshot(since))
        if path == "/api/kline":
            code = (q.get("code") or [""])[0].strip()
            name = (q.get("name") or [""])[0].strip()
            date = (q.get("date") or [""])[0].strip()
            if not code or not date:
                return self._err(400, "缺少代码或日期")
            mas_raw = (q.get("mas") or [""])[0]
            mas = (_parse_mas(mas_raw) if mas_raw
                   else _appearance()["ma_periods"])
            overlay = None
            secid = (q.get("overlay_secid") or [""])[0].strip()
            if secid:
                overlay = {
                    "secid": secid,
                    "code": (q.get("overlay_code") or [""])[0].strip(),
                    "name": (q.get("overlay_name") or [""])[0].strip(),
                    "kind": (q.get("overlay_kind") or ["index"])[0].strip(),
                }
            try:
                return self._json(_kline_payload(code, name or code, date,
                                                 mas, overlay))
            except Exception as e:  # noqa: BLE001
                return self._err(502, f"K线获取失败：{e}")
        if path == "/api/kline/min":
            code = (q.get("code") or [""])[0].strip()
            name = (q.get("name") or [""])[0].strip()
            date = (q.get("date") or [""])[0].strip()
            kind = (q.get("klt") or ["5"])[0].strip()
            if not code:
                return self._err(400, "缺少代码")
            try:
                if kind == "trend":
                    return self._json(_trend_payload(code, name or code, date))
                klt = 1 if kind == "1" else 5
                return self._json(_min_payload(code, name or code, klt, date))
            except Exception as e:  # noqa: BLE001
                return self._err(502, f"分钟数据获取失败：{e}")
        if path == "/api/favorites":
            folders, items = _read_fav_data()
            return self._json({"folders": folders, "items": items,
                               "ratings": _read_ratings(),
                               "folder_grades": _read_folder_grades()})
        if path == "/api/patterns":
            return self._json({"patterns": _load_patterns_file(),
                               "folders": _read_fav_data()[0]})
        if path == "/api/plans":
            return self._plans_get(q)
        if path == "/api/train/sessions":
            return self._train_list()
        if path == "/api/train/session":
            return self._train_detail(q)
        if path == "/api/train/overlay":
            return self._train_overlay(q)
        if path == "/api/train/round":
            return self._train_round_detail(q)
        if path == "/api/train/curve":
            return self._train_curve(q)
        if path == "/api/train/meta_opts":
            return self._train_meta_opts_get()
        if path == "/api/intra/days":
            return self._intra_days()
        if path == "/api/intra/scan":
            return self._intra_scan_status(q)
        if path == "/api/intra/kline":
            return self._intra_kline(q)
        if path == "/api/intra/watch":
            return self._intra_watch_list()
        if path == "/api/intra/preview":
            return self._intra_preview(q)
        if path == "/api/intra/sessions":
            return self._intra_list(q)
        if path == "/api/intra/session":
            return self._intra_detail(q)
        if path == "/api/settings":
            return self._json({"ai": _ai_conf(),
                               "appearance": _appearance(),
                               "criteria": _criteria_data(),
                               "ai_presets": {k: list(v) for k, v
                                              in ai.AI_PRESETS.items()},
                               "indices": [{"code": c, "name": n, "secid": s}
                                           for c, n, s in INDEX_LIST]})
        if path == "/api/boards":
            try:
                boards = data.fetch_board_list()
            except Exception as e:  # noqa: BLE001
                return self._err(502, f"板块列表获取失败：{e}")
            return self._json({"boards": [{"code": c, "name": n}
                                          for c, n in boards]})
        if path == "/api/trade":
            day = (q.get("date") or [""])[0].strip()
            if not day:
                return self._err(400, "缺少日期")
            try:
                dt = datetime.strptime(day, "%Y-%m-%d")
            except ValueError:
                return self._err(400, "日期格式错误")
            if dt.weekday() >= 5:
                return self._json({"date": day, "open": False,
                                   "reason": "周末"})
            now = time.time()
            with _trade_lock:
                hit = _trade_cache.get(day)
            if hit and now - hit[0] < (3600 if hit[1] is not None else 600):
                opened = hit[1]
            else:
                try:
                    beg = (dt - timedelta(days=20)).strftime("%Y%m%d")
                    end = (dt + timedelta(days=7)).strftime("%Y%m%d")
                    df = _fetch_secid_kline("000001", "1.000001", beg, end)
                    if df is None or df.empty:
                        raise RuntimeError("指数日K为空")
                    opened = any(str(x)[:10] == day for x in df["date"])
                except Exception:  # noqa: BLE001
                    opened = None
                with _trade_lock:
                    _trade_cache[day] = (now, opened)
            if opened is None:
                return self._json({"date": day, "open": None,
                                   "reason": "无法校验"})
            return self._json({"date": day, "open": bool(opened),
                               "reason": "" if opened else "休市"})
        if path == "/api/stats":
            job = _get_stats_job((q.get("job") or [""])[0])
            if job is None:
                return self._err(404, "任务不存在或已过期")
            return self._json(job.snapshot())
        if path == "/api/data/export":
            folders, items = _read_fav_data()
            payload = {
                "version": 1,
                "export_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "favorites": {"folders": folders, "items": items},
                "patterns": _load_patterns_file(),
                "plans": _load_plans_file(),
            }
            body = json.dumps(payload, ensure_ascii=False,
                              indent=2).encode("utf-8")
            fname = ("klinepicker_backup_"
                     + datetime.now().strftime("%Y%m%d_%H%M")
                     + ".json")
            return self._send(200, body, "application/json; charset=utf-8", {
                "Content-Disposition": f'attachment; filename="{fname}"'})
        return self._err(404, "页面不存在")

    def do_POST(self):  # noqa: N802
        url = urlparse(self.path)
        path = url.path
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > MAX_BODY:
            return self._err(413, "请求过大")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except Exception:  # noqa: BLE001
            return self._err(400, "请求格式错误")
        if not isinstance(body, dict):
            return self._err(400, "请求格式错误")

        if path == "/api/login":
            return self._login(body)
        if path == "/api/logout":
            return self._json({"ok": True}, headers={
                "Set-Cookie": f"{COOKIE_NAME}=; Path=/; Max-Age=0; "
                              "HttpOnly; SameSite=Lax"})
        if self._need_auth():
            return

        if path == "/api/screen":
            return self._start_screen(body)
        if path == "/api/rules":
            return self._rules_save(body)
        if path == "/api/screen/stop":
            job = _get_job(str(body.get("job") or ""))
            if job is not None:
                job.stop()
            return self._json({"ok": True})
        if path == "/api/settings":
            return self._settings_save(body)
        if path == "/api/ai/interpret":
            return self._ai_interpret(body)
        if path == "/api/ai/generate":
            return self._ai_generate(body)
        if path == "/api/ai/fix":
            return self._ai_fix(body)
        if path == "/api/stats/organize":
            return self._stats_start(body, "organize")
        if path == "/api/stats/run":
            return self._stats_start(body, "run")
        if path == "/api/grades":
            return self._grade_save(body)
        if path == "/api/grades/folder":
            return self._grade_folder_save(body)
        if path == "/api/ratings":
            return self._rating_save(body)
        if path == "/api/train/start":
            return self._train_start(body)
        if path == "/api/train/trade":
            return self._train_trade(body)
        if path == "/api/train/levels":
            return self._train_levels(body)
        if path == "/api/train/reveal":
            return self._train_reveal(body)
        if path == "/api/train/order":
            return self._train_order(body)
        if path == "/api/train/end":
            return self._train_end(body)
        if path == "/api/train/reset":
            return self._train_reset(body)
        if path == "/api/train/config":
            return self._train_config_save(body)
        if path == "/api/train/meta_opts":
            return self._train_meta_opts_save(body)
        if path == "/api/train/note":
            return self._train_note_save(body)
        if path == "/api/train/delete":
            return self._train_delete(body)
        if path == "/api/intra/scan":
            return self._intra_scan_start(body)
        if path == "/api/intra/watch":
            return self._intra_watch_save(body)
        if path == "/api/intra/open":
            return self._intra_open(body)
        if path == "/api/intra/step":
            return self._intra_step(body)
        if path == "/api/intra/trade":
            return self._intra_trade(body)
        if path == "/api/intra/order":
            return self._intra_order(body)
        if path == "/api/intra/close":
            return self._intra_close(body)
        if path == "/api/favorites/add":
            return self._fav_add(body)
        if path == "/api/favorites/add_bulk":
            return self._fav_add_bulk(body)
        if path == "/api/favorites/delete":
            return self._fav_delete(body)
        if path == "/api/favorites/folder":
            return self._fav_folder(body)
        if path == "/api/favorites/folder/rename":
            return self._fav_folder_rename(body)
        if path == "/api/favorites/folder/delete":
            return self._fav_folder_delete(body)
        if path == "/api/favorites/move":
            return self._fav_move(body)
        if path == "/api/plans/folder":
            return self._plan_folder_save(body)
        if path == "/api/plans/stock":
            return self._plan_stock_save(body)
        if path == "/api/plans/progress":
            return self._plan_progress_save(body)
        if path == "/api/patterns/save":
            return self._pattern_save(body)
        if path == "/api/patterns/delete":
            return self._pattern_delete(body)
        if path == "/api/data/import":
            return self._data_import(body)
        return self._err(404, "接口不存在")

    # ---- 静态文件 ----
    def _static(self, rel: str, extra: dict | None = None):
        rel = rel.replace("\\", "/").lstrip("/")
        full = os.path.realpath(os.path.join(WEB_DIR, rel))
        if not full.startswith(os.path.realpath(WEB_DIR) + os.sep):
            return self._err(404, "页面不存在")
        if not os.path.isfile(full):
            return self._err(404, "页面不存在")
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in (
                "application/javascript", "application/json",
                "application/manifest+json"):
            ctype += "; charset=utf-8"
        try:
            with open(full, "rb") as f:
                body = f.read()
        except OSError:
            return self._err(404, "页面不存在")
        cache = ("no-store, no-cache, must-revalidate, max-age=0"
                 if rel.endswith((".html", ".js", ".css", ".webmanifest"))
                 else "max-age=3600")
        headers = {"Cache-Control": cache}
        if cache.startswith("no-store"):
            headers["Pragma"] = "no-cache"
            headers["Expires"] = "0"
        if extra:
            headers.update(extra)
        self._send(200, body, ctype, headers)

    # ---- 登录 ----
    def _login(self, body: dict):
        wait = self._login_blocked()
        if wait > 0:
            return self._err(429, f"尝试过多，请 {int(wait) + 1} 秒后再试")
        pwd = str(body.get("password") or "")
        if not hmac.compare_digest(pwd, _password()):
            ip = self._client_ip()
            fails, _until = _login_fails.get(ip, (0, 0.0))
            fails += 1
            until = time.time() + 60 if fails >= 5 else 0.0
            _login_fails[ip] = (0 if fails >= 5 else fails, until)
            return self._err(401, "密码不正确")
        _login_fails.pop(self._client_ip(), None)
        token = _make_token()
        return self._json({"ok": True}, headers={
            "Set-Cookie": f"{COOKIE_NAME}={token}; Path=/; "
                          f"Max-Age={SESSION_DAYS * 86400}; "
                          "HttpOnly; SameSite=Lax"})

    # ---- 筛选 ----
    def _start_screen(self, body: dict):
        spec = body.get("pattern")
        start = str(body.get("start") or "").strip()
        end = str(body.get("end") or "").strip()
        pool = body.get("pool") or {}
        if not isinstance(spec, dict):
            return self._err(400, "条件格式错误")
        if not start or not end:
            return self._err(400, "请选择筛选日期")
        if end < start:
            return self._err(400, "结束日期不能早于开始日期")
        try:
            pattern = CompiledPattern(spec)
        except PatternError as e:
            return self._err(400, f"条件有误：{e}")
        if not isinstance(pool, dict):
            pool = {"mode": "all", "exclude": {}}
        mode = pool.get("mode")
        if mode == "custom":
            codes = [str(c).strip() for c in (pool.get("codes") or [])
                     if str(c).strip().isdigit() and len(str(c).strip()) == 6]
            if not codes:
                return self._err(400, "请输入有效的6位股票代码")
            pool = {"mode": "custom", "codes": codes}
        elif mode != "all":
            pool = {"mode": "all", "exclude": {}}
        running = _running_job()
        if running is not None:
            return self._json({"error": "已有筛选任务在运行，请等待完成或先停止",
                               "job": running.id}, 409)
        job = _register_job(ScreenJob(pool, start, end, pattern,
                                      bool(body.get("force"))))
        if job is None:
            running = _running_job()
            return self._json({"error": "已有筛选任务在运行，请等待完成或先停止",
                               "job": running.id if running else ""}, 409)
        return self._json({"job": job.id})

    # ---- 设置 / AI ----
    def _rules_save(self, body: dict):
        content = body.get("content")
        if not isinstance(content, str):
            return self._err(400, "规则格式错误")
        content = content.strip()
        if not content:
            return self._err(400, "规则内容不能为空")
        if len(content) > RULES_MAX:
            return self._err(400, f"规则最多 {RULES_MAX} 字")
        return self._json(_save_rules(content))

    def _settings_save(self, body: dict):
        d = _load_settings()
        ai_body = body.get("ai")
        if isinstance(ai_body, dict):
            conf = _ai_conf()
            for k in ("provider", "base_url", "model", "key"):
                if k in ai_body:
                    conf[k] = str(ai_body.get(k) or "").strip()
            if not conf["base_url"]:
                conf["base_url"] = ai.API_URL
            if not conf["model"]:
                conf["model"] = ai.DEFAULT_MODEL
            d["ai"] = conf
        app_body = body.get("appearance")
        if isinstance(app_body, dict):
            app = _appearance()
            for k in ("theme", "accent", "chart_bg", "up", "down"):
                if isinstance(app_body.get(k), str):
                    app[k] = app_body[k].strip()
            if isinstance(app_body.get("density"), str):
                app["density"] = app_body["density"]
            if "font_size" in app_body:
                app["font_size"] = app_body["font_size"]
            if isinstance(app_body.get("ma_periods"), list):
                app["ma_periods"] = app_body["ma_periods"]
            if isinstance(app_body.get("ma_colors"), list):
                app["ma_colors"] = app_body["ma_colors"]
            if "ma_width" in app_body:
                app["ma_width"] = app_body["ma_width"]
            d["appearance"] = app
        crit = body.get("criteria")
        if isinstance(crit, dict):
            tags = crit.get("tags")
            if isinstance(tags, dict):
                d["criteria_tags"] = {str(k): str(v) for k, v in tags.items()}
            if isinstance(crit.get("current"), str):
                d["criteria_current"] = crit["current"]
        _save_settings(d)
        return self._json({"ok": True, "ai": _ai_conf(),
                           "appearance": _appearance(),
                           "criteria": _criteria_data()})

    def _ai_ready(self) -> dict | None:
        conf = _ai_conf()
        if not conf["key"]:
            self._err(400, "请先在设置里填写 AI API Key")
            return None
        return conf

    def _ai_plan_criteria(self, body: dict) -> str:
        criteria = str(body.get("criteria") or "").strip()
        folder = str(body.get("folder") or "").strip()
        plan = _folder_plan_text(folder)
        if plan:
            criteria = (criteria + "\n\n" if criteria else "") + plan
        return criteria

    def _ai_interpret(self, body: dict):
        conf = self._ai_ready()
        if conf is None:
            return
        desc = str(body.get("description") or "").strip()
        if not desc:
            return self._err(400, "请先输入形态描述")
        plan = _folder_plan_text(str(body.get("folder") or "").strip())
        if plan:
            desc += "\n\n参考操作系统：\n" + plan
        try:
            text = ai.interpret_description(
                conf["key"], desc, model=conf["model"],
                base_url=conf["base_url"], timeout=90.0)
        except Exception as e:  # noqa: BLE001
            return self._err(502, f"AI 调用失败：{e}")
        return self._json({"text": text})

    def _ai_generate(self, body: dict):
        conf = self._ai_ready()
        if conf is None:
            return
        desc = str(body.get("description") or "").strip()
        confirmed = str(body.get("confirmed") or "").strip()
        criteria = self._ai_plan_criteria(body)
        if not desc and not confirmed:
            return self._err(400, "请先输入形态描述或整理条件")
        warning = ""
        try:
            spec = ai.generate_pattern(
                conf["key"], desc, confirmed, model=conf["model"],
                base_url=conf["base_url"], criteria=criteria, timeout=90.0)
        except Exception as e:  # noqa: BLE001
            return self._err(502, f"AI 生成失败：{e}")
        auto_fixed = False
        try:
            CompiledPattern(spec)
        except PatternError as e:
            try:
                spec = ai.fix_pattern(
                    conf["key"], desc or confirmed,
                    json.dumps(spec, ensure_ascii=False), str(e),
                    model=conf["model"], base_url=conf["base_url"],
                    timeout=90.0, criteria=criteria)
                CompiledPattern(spec)
                auto_fixed = True
            except Exception as e2:  # noqa: BLE001
                warning = f"生成的条件未通过校验，自动纠错失败：{e2}"
        return self._json({"pattern": spec, "auto_fixed": auto_fixed,
                           "warning": warning})

    def _ai_fix(self, body: dict):
        conf = self._ai_ready()
        if conf is None:
            return
        bad = body.get("bad")
        error = str(body.get("error") or "").strip()
        if not isinstance(bad, str) or not bad.strip():
            return self._err(400, "缺少待修正的条件")
        if not error:
            return self._err(400, "缺少错误信息")
        try:
            spec = ai.fix_pattern(
                conf["key"], str(body.get("description") or ""), bad, error,
                model=conf["model"], base_url=conf["base_url"], timeout=90.0,
                criteria=self._ai_plan_criteria(body))
        except Exception as e:  # noqa: BLE001
            return self._err(502, f"AI 纠错失败：{e}")
        return self._json({"pattern": spec})

    def _stats_start(self, body: dict, mode: str):
        samples = body.get("samples")
        if not isinstance(samples, list) or not samples:
            return self._err(400, "请先选择有样本的来源")
        clean = []
        for s in samples:
            if not isinstance(s, dict):
                continue
            code = str(s.get("code") or "").strip()
            date = str(s.get("date") or "").strip()
            if code and date:
                clean.append({"code": code,
                              "name": str(s.get("name") or "").strip(),
                              "date": date,
                              "folder": str(s.get("folder") or "").strip()})
        if not clean:
            return self._err(400, "样本为空")
        req = str(body.get("requirement") or "").strip()
        organized = str(body.get("organized") or "").strip()
        if mode == "organize" and not req:
            return self._err(400, "请先填写统计要求")
        if mode == "run" and not req and not organized:
            return self._err(400, "请先填写统计要求或先让 AI 整理")
        plan_context = _plan_context_for_samples(clean)
        job = _register_stats_job(StatsJob(mode, req, clean, organized,
                                           plan_context=plan_context))
        return self._json({"job": job.id})

    # ---- 操作系统 / 个股操作 ----
    def _plans_get(self, q: dict):
        folder = (q.get("folder") or [""])[0].strip() or DEFAULT_FAV_FOLDER
        code = (q.get("code") or [""])[0].strip()
        plans = _load_plans_file()
        folder_plan = _plan_fields(plans["folder_plans"].get(folder) or {},
                                   FOLDER_PLAN_FIELDS)
        stock_plan = None
        if code:
            stored = plans["stock_plans"].get(_plan_key(folder, code))
            stock_plan = (_plan_fields(stored, STOCK_PLAN_FIELDS)
                          if isinstance(stored, dict)
                          else _stock_plan_default(folder_plan))
        progress = plans["progress"].get(folder) or {}
        return self._json({
            "folder": folder,
            "code": code,
            "folder_plan": folder_plan,
            "stock_plan": stock_plan,
            "progress": progress if isinstance(progress, dict) else {},
            "folder_labels": FOLDER_PLAN_LABELS,
            "stock_labels": STOCK_PLAN_LABELS,
        })

    def _plan_folder_save(self, body: dict):
        folder = str(body.get("folder") or "").strip() or DEFAULT_FAV_FOLDER
        plans = _load_plans_file()
        plans["folder_plans"][folder] = _plan_fields(body, FOLDER_PLAN_FIELDS)
        plans["folder_plans"][folder]["updated"] = datetime.now().strftime(
            "%Y-%m-%d %H:%M:%S")
        _save_plans_file(plans)
        return self._json({"ok": True, "folder": folder,
                           "folder_plan": plans["folder_plans"][folder]})

    def _plan_stock_save(self, body: dict):
        folder = str(body.get("folder") or "").strip() or DEFAULT_FAV_FOLDER
        code = str(body.get("code") or "").strip()
        if not code:
            return self._err(400, "缺少股票代码")
        plans = _load_plans_file()
        key = _plan_key(folder, code)
        plan = _plan_fields(body, STOCK_PLAN_FIELDS)
        plan["updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        plans["stock_plans"][key] = plan
        _save_plans_file(plans)
        return self._json({"ok": True, "key": key, "stock_plan": plan})

    def _plan_progress_save(self, body: dict):
        folder = str(body.get("folder") or "").strip() or DEFAULT_FAV_FOLDER
        plans = _load_plans_file()
        try:
            index = int(body.get("index"))
        except (TypeError, ValueError):
            index = 0
        plans["progress"][folder] = {
            "index": max(0, index),
            "code": str(body.get("code") or "").strip(),
            "date": str(body.get("date") or "").strip(),
            "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        _save_plans_file(plans)
        return self._json({"ok": True, "progress": plans["progress"][folder]})

    # ---- 收藏夹 ----
    def _grade_save(self, body: dict):
        """保存/删除某个选股条件的等级标准。"""
        pat = str(body.get("pattern_name") or "自定义条件").strip()
        schemes = _read_grades()
        if body.get("delete"):
            schemes.pop(pat, None)
            folders = _read_folder_grades()
            folders = {k: v for k, v in folders.items() if v != pat}
            _write_grades(schemes, folders)
            return self._json({"ok": True, "grades": schemes,
                               "folder_grades": folders})
        name = str(body.get("name") or "").strip() or (pat + "等级")
        raw = body.get("reqs") if isinstance(body.get("reqs"), dict) else {}
        schemes[pat] = {
            "name": name,
            "reqs": {g: str(raw.get(g) or "").strip() for g in "ABCDEF"},
        }
        _write_grades(schemes)
        return self._json({"ok": True, "grades": schemes,
                           "folder_grades": _read_folder_grades()})

    def _grade_folder_save(self, body: dict):
        """给收藏夹指定评价标准。"""
        folder = str(body.get("folder") or "").strip()
        pat = str(body.get("pattern_name") or "").strip()
        if not folder:
            return self._err(400, "请先选择收藏夹")
        schemes = _read_grades()
        if pat and pat not in schemes:
            return self._err(400, "该选股条件还没有等级标准")
        folders = _read_folder_grades()
        if pat:
            folders[folder] = pat
        else:
            folders.pop(folder, None)
        _write_grades(schemes, folders)
        return self._json({"ok": True, "folder_grades": folders})

    def _rating_save(self, body: dict):
        """按收藏标识码设置/清除评级（A-F）。"""
        uid = str(body.get("uid") or "").strip()
        grade = str(body.get("grade") or "").strip().upper()
        if not uid:
            return self._err(400, "缺少标识码")
        if grade not in ("", "A", "B", "C", "D", "E", "F"):
            return self._err(400, "评级只能是 A-F")
        ratings = _read_ratings()
        if grade:
            ratings[uid] = grade
        else:
            ratings.pop(uid, None)
        _write_ratings(ratings)
        return self._json({"ok": True, "ratings": ratings})

    # ---- 双盲训练 ----
    def _train_list(self):
        with _train_lock:
            raw = _read_train_raw()
        sessions = sorted(raw.get("sessions") or [],
                          key=lambda s: s.get("created") or 0, reverse=True)
        rounds = []
        for s in sessions:
            try:
                rounds.extend(_train_rounds(s))
            except Exception:  # noqa: BLE001
                continue
        rounds.sort(key=lambda r: r.get("created") or 0, reverse=True)
        capital = raw.get("capital")
        if capital is None:
            # 旧数据没有账户资金字段：用最近一局的结算资金，没有则用默认本金
            ended = [s for s in sessions if s.get("status") == "ended"]
            capital = _train_stats(ended[0])["equity"] if ended else TRAIN_BASE_DEFAULT
        summaries = []
        for s in sessions:
            try:
                st = _train_stats(s)
            except Exception:  # noqa: BLE001
                continue
            row = {"id": s.get("id"), "created": s.get("created"),
                   "start_date": s.get("start_date"), "status": s.get("status"),
                   "base": st["base"], "equity": st["equity"],
                   "profit": st["profit"], "return": st["return"],
                   "trades": st["trades"], "closed": st["closed"]}
            if s.get("status") == "ended":
                row["code"] = s.get("code")
                row["name"] = s.get("name")
            summaries.append(row)
        return self._json({
            "rounds": rounds,
            "capital": capital,
            "sessions": summaries,
            "base_default": TRAIN_BASE_DEFAULT,
            "pre_bars_default": TRAIN_PRE_BARS_DEFAULT,
            "forward_default": TRAIN_FWD_BARS_DEFAULT,
            "config": _load_settings().get("train_config") or {},
            "meta_options": _train_meta_options(raw),
            "meta_opts": _train_meta_user_opts(raw),
            "meta_req": _train_meta_req(raw),
        })

    def _train_config_save(self, body: dict):
        """保存训练配置（选股范围/日期/K线数/本金），下次自动带出。"""
        cfg = body.get("config")
        if not isinstance(cfg, dict):
            return self._err(400, "参数错误")
        clean: dict = {}
        pool = cfg.get("pool")
        if isinstance(pool, dict):
            p = {"mode": "custom" if pool.get("mode") == "custom" else "all"}
            if p["mode"] == "custom":
                codes = [str(c).strip() for c in (pool.get("codes") or [])][:2000]
                p["codes"] = [c for c in codes if c.isdigit() and len(c) == 6]
            else:
                ex = pool.get("exclude") or {}
                p["exclude"] = {k: bool(ex.get(k, True))
                                for k in ("st", "star", "chinext", "bse")}
            clean["pool"] = p
        for k in ("date_start", "date_end"):
            v = str(cfg.get(k) or "").strip()[:10]
            if len(v) == 10 and v[4] == "-" and v[7] == "-":
                clean[k] = v
        for k, lo, hi in (("pre_bars", 10, 400), ("forward_days", 20, 600)):
            try:
                n = int(cfg.get(k))
            except (TypeError, ValueError):
                continue
            clean[k] = max(lo, min(hi, n))
        try:
            base = float(cfg.get("base"))
            if base >= 1000:
                clean["base"] = base
        except (TypeError, ValueError):
            pass
        settings = _load_settings()
        settings["train_config"] = clean
        _save_settings(settings)
        return self._json({"ok": True, "config": clean})

    def _train_meta_opts_get(self):
        raw = _read_train_raw()
        return self._json({"meta_opts": _train_meta_user_opts(raw),
                           "meta_req": _train_meta_req(raw)})

    def _train_meta_opts_save(self, body: dict):
        opts = _train_save_meta_user_opts(body or {})
        return self._json({"ok": True, "meta_opts": opts,
                           "meta_req": _train_meta_req(_read_train_raw())})

    # ---------------- 五分钟训练（手机端） ----------------
    def _intra_days(self):
        """可选日期范围：不再受5分钟数据限制，分钟数据后续可导入。"""
        today = datetime.now()
        return self._json({
            "days": [],
            "from": (today - timedelta(days=365 * 5)).strftime("%Y-%m-%d"),
            "to": today.strftime("%Y-%m-%d"),
        })

    def _intra_scan_start(self, body: dict):
        date = str((body or {}).get("date") or "").strip()
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except ValueError:
            return self._err(400, "请先选择交易日期")
        pool = (body or {}).get("pool") or {}
        key = json.dumps({"date": date, "pool": pool}, sort_keys=True,
                         ensure_ascii=False)
        with _INTRA_SCAN_LOCK:
            # 相同参数的已完成任务直接复用，避免重复取数
            for job in _INTRA_SCANS.values():
                if job["key"] == key and job["finished"] and not job["error"]:
                    return self._json({"job": job["id"], "reused": True})
            _INTRA_SCAN_SEQ[0] += 1
            jid = f"S{_INTRA_SCAN_SEQ[0]:04d}"
            job = {"id": jid, "key": key, "date": date, "done": 0,
                   "total": 0, "items": [], "error": "", "finished": False,
                   "started": time.time()}
            _INTRA_SCANS[jid] = job
            while len(_INTRA_SCANS) > INTRA_SCAN_KEEP:
                oldest = sorted(_INTRA_SCANS.values(),
                                key=lambda x: x["started"])[0]
                if oldest["finished"]:
                    _INTRA_SCANS.pop(oldest["id"], None)
                else:
                    break
        threading.Thread(target=_intra_scan_run, args=(job, pool, date),
                         daemon=True).start()
        return self._json({"job": jid})

    def _intra_scan_status(self, q: dict):
        jid = (q.get("job") or [""])[0].strip()
        with _INTRA_SCAN_LOCK:
            job = _INTRA_SCANS.get(jid)
            if job is None:
                return self._err(404, "任务不存在")
            items = list(job["items"])
            done, total = job["done"], job["total"]
            finished, error = job["finished"], job["error"]
        items.sort(key=lambda x: (x["amount"] is None,
                                  -(x["amount"] or 0)))
        return self._json({"job": jid, "done": done, "total": total,
                           "finished": finished, "error": error,
                           "items": items[:INTRA_LIST_LIMIT],
                           "shown": min(len(items), INTRA_LIST_LIMIT)})

    def _intra_preview(self, q: dict):
        """选股预览：截至所选日期的日K，不含之后的数据。"""
        code = (q.get("code") or [""])[0].strip()
        date = (q.get("date") or [""])[0].strip()
        if not code or not date:
            return self._err(400, "缺少代码或日期")
        try:
            return self._json(_intra_day_payload(code, date))
        except ValueError:
            return self._err(400, "日期格式错误")
        except Exception as e:  # noqa: BLE001
            return self._err(502, f"日K获取失败：{e}")

    def _intra_kline(self, q: dict):
        """个股历史K线：日K（截至所选日期）或五分钟（全部已取到的分钟数据）。"""
        code = (q.get("code") or [""])[0].strip()
        date = (q.get("date") or [""])[0].strip()
        mode = (q.get("mode") or ["day"])[0].strip()
        if not code:
            return self._err(400, "缺少代码")
        try:
            if mode == "min5":
                out = _intra_min_payload(code)
                out["name"] = _intra_name(code)
                out["match_date"] = date
                return self._json(out)
            return self._json(_intra_day_payload(code, date))
        except Exception as e:  # noqa: BLE001
            return self._err(502, str(e))

    def _intra_watch_list(self):
        return self._json({"items": web_intra.list_watch()})

    def _intra_watch_save(self, body: dict):
        body = body or {}
        code = str(body.get("code") or "").strip()
        if not code:
            return self._err(400, "缺少代码")
        if str(body.get("action") or "add") == "del":
            return self._json({"items": web_intra.remove_watch(code)})
        name = str(body.get("name") or code).strip()
        date = str(body.get("date") or "").strip()
        return self._json({"items": web_intra.add_watch(code, name, date)})

    def _intra_list(self, q: dict):
        try:
            n = int((q.get("n") or ["30"])[0])
        except (TypeError, ValueError):
            n = 30
        return self._json({"items": web_intra.list_sessions(max(1, min(100, n)))})

    def _intra_detail(self, q: dict):
        sid = (q.get("id") or [""])[0].strip()
        s = web_intra.get_session(sid) if sid else None
        if s is None:
            return self._err(404, "训练记录不存在")
        return self._json(web_intra.public(s, with_bars=True))

    def _intra_open(self, body: dict):
        code = str(body.get("code") or "").strip()
        date = str(body.get("date") or "").strip()
        name = str(body.get("name") or code).strip()
        if not code or not date:
            return self._err(400, "缺少代码或日期")
        with _train_lock:
            base = float(_read_train_raw().get("capital")
                         or TRAIN_BASE_DEFAULT)
        try:
            sess = web_intra.open_session(code, name, date, base)
        except Exception as e:  # noqa: BLE001
            return self._err(502, f"开盘失败：{e}")
        return self._json(web_intra.public(sess, with_bars=True))

    def _intra_step(self, body: dict):
        sid = str(body.get("session_id") or "").strip()
        try:
            n = int(body.get("n") or 1)
        except (TypeError, ValueError):
            n = 1
        s = web_intra.get_session(sid) if sid else None
        if s is None:
            return self._err(404, "训练记录不存在")
        r = web_intra.step(s, max(1, min(48, n)))
        return self._json({"events": r["events"],
                           "session": web_intra.public(s, with_bars=True)})

    def _intra_trade(self, body: dict):
        sid = str(body.get("session_id") or "").strip()
        action = str(body.get("action") or "").strip().lower()
        if action not in ("buy", "sell"):
            return self._err(400, "参数错误")
        s = web_intra.get_session(sid) if sid else None
        if s is None:
            return self._err(404, "训练记录不存在")
        if s.get("status") != "active":
            return self._err(400, "本局已结束")
        price = body.get("price")
        try:
            t = web_intra.trade(s, action,
                                float(price) if price not in (None, "") else None)
        except RuntimeError as e:
            return self._err(400, str(e))
        return self._json({"trade": t,
                           "session": web_intra.public(s, with_bars=True)})

    def _intra_order(self, body: dict):
        sid = str(body.get("session_id") or "").strip()
        s = web_intra.get_session(sid) if sid else None
        if s is None:
            return self._err(404, "训练记录不存在")
        if body.get("clear"):
            s["order"] = None
            web_intra.flush()
            return self._json({"ok": True, "order": None,
                               "session": web_intra.public(s, with_bars=True)})
        action = str(body.get("action") or "buy").strip().lower()
        kind = str(body.get("type") or "breakout").strip().lower()
        try:
            price = float(body.get("price"))
        except (TypeError, ValueError):
            return self._err(400, "填写挂单价")
        try:
            order = web_intra.place_order(s, action, kind, price)
        except RuntimeError as e:
            return self._err(400, str(e))
        return self._json({"ok": True, "order": order,
                           "session": web_intra.public(s, with_bars=True)})

    def _intra_close(self, body: dict):
        sid = str(body.get("session_id") or "").strip()
        s = web_intra.get_session(sid) if sid else None
        if s is None:
            return self._err(404, "训练记录不存在")
        res = web_intra.close_session(s)
        web_intra.flush()
        # 资金结转：本局结算后的总资金进入账户，下一局沿用
        with _train_lock:
            raw = _read_train_raw()
            raw["capital"] = float(res.get("equity") or 0)
            _write_train_raw(raw)
            _flush_train_raw()
        return self._json({"result": res,
                           "session": web_intra.public(s, with_bars=True)})


    def _train_round_detail(self, q: dict):
        rid = (q.get("id") or [""])[0].strip()
        if not rid:
            return self._err(400, "缺少建仓标识码")
        sid = rid.split("-")[0]
        with _train_lock:
            raw = _read_train_raw()
        for s in raw.get("sessions") or []:
            if s.get("id") == sid:
                try:
                    return self._json(_train_round_public(s, rid))
                except KeyError:
                    return self._err(404, "建仓记录不存在")
        return self._err(404, "训练记录不存在")

    def _train_note_save(self, body: dict):
        """保存某一笔建仓的复盘笔记，空字符串表示清空。"""
        rid = str(body.get("id") or "").strip()
        note = body.get("note")
        if not rid:
            return self._err(400, "缺少建仓标识码")
        if not isinstance(note, str):
            return self._err(400, "笔记格式错误")
        note = note.strip()
        if len(note) > 2000:
            return self._err(400, "笔记最多 2000 字")
        sid = rid.split("-")[0]
        with _train_lock:
            raw = _read_train_raw()
            session = next((s for s in raw.get("sessions") or []
                            if s.get("id") == sid), None)
            if session is None:
                return self._err(404, "训练记录不存在")
            trade = next((t for t in session.get("trades") or []
                          if t.get("id") == rid and t.get("action") == "buy"), None)
            if trade is None:
                return self._err(404, "建仓记录不存在")
            trade["note"] = note
            _write_train_raw(raw)
            _flush_train_raw()   # 笔记是用户显式保存，立即落盘
        return self._json({"ok": True, "id": rid, "note": note})

    def _train_detail(self, q: dict):
        sid = (q.get("id") or [""])[0].strip()
        if not sid:
            return self._err(400, "缺少会话ID")
        with _train_lock:
            raw = _read_train_raw()
        for s in raw.get("sessions") or []:
            if s.get("id") == sid:
                return self._json(_train_session_public(s, include_chart=True))
        return self._err(404, "训练记录不存在")

    def _train_overlay(self, q: dict):
        """训练图上的指数叠加：按该局K线日期切一份指数数据。"""
        sid = (q.get("id") or [""])[0].strip()
        secid = (q.get("secid") or [""])[0].strip()
        code = (q.get("code") or [""])[0].strip()
        if not sid or not secid or not code:
            return self._err(400, "缺少参数")
        with _train_lock:
            raw = _read_train_raw()
        session = None
        for s in raw.get("sessions") or []:
            if s.get("id") == sid:
                session = s
                break
        if session is None:
            return self._err(404, "训练记录不存在")
        dates = (session.get("chart") or {}).get("dates") or []
        ov = _overlay_payload({
            "secid": secid, "code": code,
            "name": (q.get("name") or [code])[0].strip(),
            "kind": (q.get("kind") or ["index"])[0].strip(),
        }, dates)
        if ov is None:
            return self._json({"overlay": None,
                               "overlay_error": (q.get("name") or [code])[0]})
        return self._json({"overlay": ov})

    def _train_curve(self, q: dict):
        """资金成长曲线：默认全部训练按笔累计，也可看单局。"""
        sid = (q.get("id") or [""])[0].strip()
        with _train_lock:
            raw = _read_train_raw()
        if not sid or sid == "account":
            curve = _train_account_curve(raw)
            return self._json({"id": "account", "status": "account",
                               "start_date": "", "base": curve["base"],
                               "dates": curve["dates"], "values": curve["values"],
                               "trades": curve.get("trades", 0),
                               "sessions": curve.get("sessions", 0)})
        for s in raw.get("sessions") or []:
            if s.get("id") == sid:
                curve = _train_equity_curve(s)
                return self._json({"id": sid, "status": s.get("status"),
                                   "start_date": s.get("start_date"),
                                   "base": curve["base"], "dates": curve["dates"],
                                   "values": curve["values"],
                                   "trades": curve.get("trades", 0)})
        return self._err(404, "训练记录不存在")

    def _train_start(self, body: dict):
        pool = body.get("pool") if isinstance(body.get("pool"), dict) else {}
        date_start = str(body.get("date_start") or "").strip()
        date_end = str(body.get("date_end") or "").strip()
        if not date_start or not date_end:
            return self._err(400, "请选择起点日期范围")
        if date_end < date_start:
            return self._err(400, "结束日期不能早于开始日期")
        try:
            pre_bars = int(body.get("pre_bars") or TRAIN_PRE_BARS_DEFAULT)
        except (TypeError, ValueError):
            pre_bars = TRAIN_PRE_BARS_DEFAULT
        pre_bars = max(10, min(400, pre_bars))
        try:
            forward_days = int(body.get("forward_days")
                               or body.get("forward_bars")
                               or TRAIN_FWD_BARS_DEFAULT)
        except (TypeError, ValueError):
            forward_days = TRAIN_FWD_BARS_DEFAULT
        forward_days = max(20, min(600, forward_days))
        try:
            base = float(body.get("base") or TRAIN_BASE_DEFAULT)
        except (TypeError, ValueError):
            base = TRAIN_BASE_DEFAULT
        base = max(1000.0, base)
        mas = _appearance()["ma_periods"]
        try:
            sample = _train_pick_sample(pool, date_start, date_end,
                                        pre_bars, forward_days, mas)
        except Exception as e:  # noqa: BLE001
            return self._err(502, f"选取样本失败：{e}")
        chart = sample["chart"]
        stock = sample["stock"]
        with _train_lock:
            raw = _read_train_raw()
            # 本金结转：有账户资金就用账户资金（上一局结算后的总资金）
            base = float(raw.get("capital") or base)
            sid = _train_new_id(raw)
            session = {
                "id": sid,
                "created": time.time(),
                "code": stock["code"],
                "name": stock["name"],
                "start_date": chart["match_date"],
                "pre_bars": pre_bars,
                "forward_days": forward_days,
                "base": base,
                "status": "active",
                "trades": [],
                "chart": chart,
            }
            raw["sessions"].append(session)
            if len(raw["sessions"]) > TRAIN_MAX_SESSIONS:
                raw["sessions"] = raw["sessions"][-TRAIN_MAX_SESSIONS:]
            _write_train_raw(raw)
        return self._json(_train_session_public(session, include_chart=True))

    def _train_trade(self, body: dict):
        sid = str(body.get("session_id") or "").strip()
        action = str(body.get("action") or "").strip().lower()
        date = str(body.get("date") or "").strip()
        if not sid or action not in ("buy", "sell") or not date:
            return self._err(400, "参数错误")
        with _train_lock:
            raw = _read_train_raw()
            session = None
            for s in raw.get("sessions") or []:
                if s.get("id") == sid:
                    session = s
                    break
            if session is None:
                return self._err(404, "训练记录不存在")
            if session.get("status") == "ended":
                return self._err(400, "该训练已结束")
            chart = session.get("chart") or {}
            dates = chart.get("dates") or []
            if date not in dates:
                return self._err(400, "日期不在图表范围内")
            date_idx = dates.index(date)
            # 客户端“下一日”本地推进揭示；上报当前揭示进度，服务端持久化
            stored_reveal = int(chart.get("reveal_end") or 0)
            try:
                client_reveal = int(body.get("reveal_end"))
            except (TypeError, ValueError):
                client_reveal = None
            reveal_end = (max(stored_reveal, client_reveal)
                          if client_reveal is not None else stored_reveal)
            reveal_end = min(reveal_end, len(dates) - 1)
            if date_idx > reveal_end:
                return self._err(400, "该日尚未揭示")
            chart["reveal_end"] = reveal_end
            price = _train_close_price(chart, date)
            if price is None or price <= 0:
                return self._err(400, "取不到当日收盘价")
            # 校验动作与持仓一致（满仓进出）
            trades = session.get("trades") or []
            holding = False
            for t in trades:
                if t.get("action") == "buy":
                    holding = True
                elif t.get("action") == "sell":
                    holding = False
            if action == "buy" and holding:
                return self._err(400, "已持仓，请先卖出")
            if action == "sell" and not holding:
                return self._err(400, "当前空仓，无法卖出")
            if action == "sell":
                # T+1：买入当天不能卖出（含条件单成交当日）
                op = _train_stats(session).get("open_position")
                if op and op.get("date") == date:
                    return self._err(400, "买入当天不能卖出，请下一日再操作")
            tid = f"{sid}-{action.upper()}{len([t for t in trades if t.get('action') == action]) + 1:02d}"
            trade = {"id": tid, "action": action, "date": date,
                     "price": price, "ts": time.time()}
            if action == "buy":
                meta = _train_meta(body.get("meta"))
                if meta:
                    trade["meta"] = meta
            trades.append(trade)
            session["trades"] = trades
            if action == "buy":
                # 手动建仓后，挂着的买入条件单作废
                session.pop("order", None)
            elif (session.get("order") or {}).get("action") == "sell":
                # 手动卖出后，挂着的卖出单也作废
                session.pop("order", None)
            _write_train_raw(raw)
            return self._json(_train_session_public(session, include_chart=False))

    def _train_reveal(self, body: dict):
        """同步揭示进度，让持仓浮盈在历史/总战绩里与图上一致。"""
        sid = str(body.get("session_id") or "").strip()
        try:
            reveal_end = int(body.get("reveal_end"))
        except (TypeError, ValueError):
            return self._err(400, "参数错误")
        with _train_lock:
            raw = _read_train_raw()
            for s in raw.get("sessions") or []:
                if s.get("id") == sid:
                    chart = s.get("chart") or {}
                    n = len(chart.get("dates") or [])
                    if n:
                        last = n - 1
                        cur = int(chart.get("reveal_end") or 0)
                        new = min(last, max(cur, reveal_end))
                        executed = None
                        bought = None
                        # 揭示没推进就不写盘：前端关闭页面、重复上报等场景会
                        # 大量发送相同 reveal_end，照写会白白阻塞请求
                        if new > cur:
                            # 持仓还没设止盈止损：不许继续揭示，避免连点跳过设置
                            op = _train_stats(s).get("open_position")
                            if op and _train_trade_missing_levels(s, op.get("id")):
                                return self._json({
                                    "ok": True, "executed": None, "bought": None,
                                    "need_levels": True,
                                    "session": _train_session_public(
                                        s, include_chart=False)["session"]})
                            chart["reveal_end"] = new
                            if s.get("status") != "ended":
                                executed = _train_auto_sell(s, cur, new)
                                if not executed:
                                    executed = _train_auto_execute(s, cur, new)
                                if not executed:
                                    bought = _train_auto_buy(s, cur, new)
                            # 成交/买入这类关键节点立即落盘，普通推进节流
                            _write_train_progress(
                                raw, force=bool(executed or bought))
                        out = {"ok": True, "executed": executed, "bought": bought}
                        if executed or bought:
                            out["session"] = _train_session_public(
                                s, include_chart=False)["session"]
                        return self._json(out)
                    return self._json({"ok": True, "executed": None, "bought": None})
            return self._err(404, "训练记录不存在")

    def _train_levels(self, body: dict):
        """建仓后设置止盈止损：止损可设在买入价上方（保本/移动止损），但必须低于止盈。"""
        sid = str(body.get("session_id") or "").strip()
        tid = str(body.get("trade_id") or "").strip()
        try:
            take = float(body.get("take_profit"))
            stop = float(body.get("stop_loss"))
        except (TypeError, ValueError):
            return self._err(400, "请输入止盈价和止损价")
        if not sid or not tid:
            return self._err(400, "参数错误")
        with _train_lock:
            raw = _read_train_raw()
            session = None
            for s in raw.get("sessions") or []:
                if s.get("id") == sid:
                    session = s
                    break
            if session is None:
                return self._err(404, "训练记录不存在")
            if session.get("status") == "ended":
                return self._err(400, "该训练已结束")
            trade = None
            for t in session.get("trades") or []:
                if t.get("id") == tid and t.get("action") == "buy":
                    trade = t
                    break
            if trade is None:
                return self._err(404, "建仓记录不存在")
            price = float(trade.get("price") or 0)
            open_pos = _train_stats(session).get("open_position")
            if not open_pos or open_pos.get("id") != tid:
                return self._err(400, "该笔建仓已平仓，无需再设置")
            old_take = trade.get("take_profit")
            old_stop = trade.get("stop_loss")
            if old_take is None and old_stop is None:
                # 首次设置：止盈要在买入价上方；止损上下都行，只要求低于止盈
                if take <= price:
                    return self._err(400, "止盈价必须高于买入价")
            else:
                # 之后随走势调整：两个价位都只能上移，不能下移
                if old_take is not None and take < float(old_take) - 1e-9:
                    return self._err(400, "止盈位只能上移，不能下移")
                if old_stop is not None and stop < float(old_stop) - 1e-9:
                    return self._err(400, "止损位只能上移，不能下移")
            if stop >= take:
                return self._err(400, "止损价必须低于止盈价")
            trade["take_profit"] = round(take, 3)
            trade["stop_loss"] = round(stop, 3)
            _write_train_raw(raw)
            return self._json({"ok": True,
                               "take_profit": trade["take_profit"],
                               "stop_loss": trade["stop_loss"]})

    def _train_order(self, body: dict):
        """条件单：买入单触发后自动建仓；卖出单当天没成交则次日开盘卖出。"""
        sid = str(body.get("session_id") or "").strip()
        if not sid:
            return self._err(400, "缺少会话ID")
        with _train_lock:
            raw = _read_train_raw()
            session = None
            for s in raw.get("sessions") or []:
                if s.get("id") == sid:
                    session = s
                    break
            if session is None:
                return self._err(404, "训练记录不存在")
            if session.get("status") == "ended":
                return self._err(400, "该训练已结束")
            if body.get("clear"):
                session.pop("order", None)
                _write_train_raw(raw)
                return self._json({"ok": True, "order": None})
            chart = session.get("chart") or {}
            action = str(body.get("action") or "buy").strip().lower()
            if action not in ("buy", "sell"):
                return self._err(400, "条件单方向错误")
            stat = _train_stats(session)
            holding = bool(stat.get("holding"))
            if action == "buy" and holding:
                return self._err(400, "持仓中，不能设置买入条件单")
            if action == "sell" and not holding:
                return self._err(400, "空仓，不能设置卖出条件单")
            kind = str(body.get("type") or "breakout").strip().lower()
            if kind not in ("breakout", "pullback"):
                return self._err(400, "条件单类型错误")
            try:
                price = float(body.get("price"))
            except (TypeError, ValueError):
                return self._err(400, "请输入触发价")
            if price <= 0:
                return self._err(400, "触发价必须大于 0")
            last = None
            close = chart.get("close") or []
            dates = chart.get("dates") or []
            idx = int(chart.get("reveal_end") or 0)
            # 以用户图上实际看到的最新揭示K线为准：服务端 reveal_end 只增不减，
            # 多端/重开页面时可能比本地更靠后，直接用它会拿到更晚的收盘价，
            # 导致“突破价已高于当前价却被拒”。
            try:
                client_rev = int(body.get("reveal_end"))
                idx = max(0, min(idx, client_rev))
            except (TypeError, ValueError):
                pass
            if 0 <= idx < len(close) and close[idx] is not None:
                last = float(close[idx])
            ref_day = dates[idx] if 0 <= idx < len(dates) else ""
            if action == "sell":
                op = stat.get("open_position") or {}
                # T+1：买入当天不能卖，挂单也要等下一日
                if ref_day and op.get("date") and ref_day <= op["date"]:
                    return self._err(400, "买入当天不能卖出，请下一日再挂")
            if last:
                tip = f"{last}（{ref_day} 收盘）" if ref_day else str(last)
                side = "卖出" if action == "sell" else "买入"
                if kind == "breakout" and price <= last + 1e-9:
                    return self._err(400, f"突破{side}价需高于当前价 {tip}")
                if kind == "pullback" and price >= last - 1e-9:
                    return self._err(400, f"回调{side}价需低于当前价 {tip}")
            order = {"action": action, "type": kind,
                     "price": round(price, 3), "date": ref_day,
                     "ts": time.time()}
            if action == "buy":
                meta = _train_meta(body.get("meta"))
                if meta:
                    order["meta"] = meta
            session["order"] = order
            _write_train_raw(raw)
            return self._json({"ok": True, "order": session["order"]})

    def _train_end(self, body: dict):
        sid = str(body.get("session_id") or "").strip()
        if not sid:
            return self._err(400, "缺少会话ID")
        with _train_lock:
            raw = _read_train_raw()
            session = None
            for s in raw.get("sessions") or []:
                if s.get("id") == sid:
                    session = s
                    break
            if session is None:
                return self._err(404, "训练记录不存在")
            first_end = session.get("status") != "ended"
            if first_end:
                # 按结束当日已揭示K线结算，并把总资金结转给下一局
                ch = session.get("chart") or {}
                _train_settle_at_last(session)   # K线到底时持仓按收盘价结算
                session["settle_idx"] = int(ch.get("reveal_end") or 0)
                raw["capital"] = _train_stats(session)["equity"]
            session["status"] = "ended"
            session.pop("order", None)
            _write_train_raw(raw)
            _flush_train_raw()   # 本局结束：同步落盘，避免服务重启丢数据
            return self._json(_train_session_public(session, include_chart=True))

    def _train_reset(self, body: dict):
        """重置账户总资金；之后的每一局从该本金重新开始。历史记录保留。"""
        try:
            base = float(body.get("base") or TRAIN_BASE_DEFAULT)
        except (TypeError, ValueError):
            base = TRAIN_BASE_DEFAULT
        base = max(1000.0, base)
        with _train_lock:
            raw = _read_train_raw()
            raw["capital"] = base
            # 资金曲线同步重置：只统计这之后的训练
            raw["curve_start"] = time.time()
            _write_train_raw(raw)
            _flush_train_raw()
        return self._json({"ok": True, "capital": base})

    def _train_delete(self, body: dict):
        sid = str(body.get("session_id") or "").strip()
        if not sid:
            return self._err(400, "缺少会话ID")
        with _train_lock:
            raw = _read_train_raw()
            before = len(raw.get("sessions") or [])
            raw["sessions"] = [s for s in (raw.get("sessions") or [])
                               if s.get("id") != sid]
            if len(raw["sessions"]) == before:
                return self._err(404, "训练记录不存在")
            _write_train_raw(raw)
            _flush_train_raw()
        return self._json({"ok": True})

    def _fav_add(self, body: dict):
        code = str(body.get("code") or "").strip()
        name = str(body.get("name") or "").strip()
        date = str(body.get("date") or "").strip()
        pname = str(body.get("pattern_name") or "自定义条件").strip()
        spec = body.get("pattern") if isinstance(body.get("pattern"), dict) else None
        folder = str(body.get("folder") or "").strip()
        if not code or not date:
            return self._err(400, "缺少代码或日期")
        folders, items = _read_fav_data()
        if not folder:
            linked = str((_load_patterns_file().get(pname) or {}).get("fav_folder", ""))
            folder = linked if linked in folders else DEFAULT_FAV_FOLDER
        if folder not in folders:
            folders.append(folder)
        for it in items:
            if (it.get("code") == code and it.get("date") == date
                    and it.get("pattern_name") == pname
                    and it.get("folder") == folder):
                return self._json({"ok": True, "duplicate": True,
                                   "folder": folder})
        items.append({"code": code, "name": name or code, "date": date,
                      "pattern_name": pname, "pattern": spec, "folder": folder,
                      "added": datetime.now().strftime("%Y-%m-%d %H:%M")})
        _write_fav_data(folders, items)
        return self._json({"ok": True, "folder": folder, "folders": folders})

    def _fav_add_bulk(self, body: dict):
        """把筛选结果整批加入指定收藏夹。

        传 job 时以服务端任务里的全部命中为准，避免前端只拿到部分批次。
        """
        pname = str(body.get("pattern_name") or "自定义条件").strip()
        spec = body.get("pattern") if isinstance(body.get("pattern"), dict) else None
        job_id = str(body.get("job") or "").strip()
        raw = body.get("items")
        if job_id:
            job = _get_job(job_id)
            if job is None:
                return self._err(404, "筛选任务已过期，请重新筛选后再试")
            raw = [{"code": m.get("code"), "name": m.get("name"),
                    "date": m.get("date")}
                   for m in job.snapshot(0)["matches"]]
        if not isinstance(raw, list) or not raw:
            return self._err(400, "没有可收藏的结果")
        folders, items = _read_fav_data()
        folder = str(body.get("folder") or "").strip()
        if not folder:
            linked = str((_load_patterns_file().get(pname) or {}).get("fav_folder", ""))
            folder = linked if linked in folders else DEFAULT_FAV_FOLDER
        if folder not in folders:
            folders.append(folder)
        existing = {(it.get("code"), it.get("date"), it.get("pattern_name"),
                     it.get("folder")) for it in items}
        added = dup = 0
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        for it in raw:
            if not isinstance(it, dict):
                continue
            code = str(it.get("code") or "").strip()
            date = str(it.get("date") or "").strip()
            if not code or not date:
                continue
            key = (code, date, pname, folder)
            if key in existing:
                dup += 1
                continue
            existing.add(key)
            items.append({"code": code,
                          "name": str(it.get("name") or code),
                          "date": date, "pattern_name": pname,
                          "pattern": spec, "folder": folder,
                          "added": stamp})
            added += 1
        _write_fav_data(folders, items)
        return self._json({"ok": True, "folder": folder, "folders": folders,
                           "added": added, "duplicate": dup,
                           "total": len(raw)})

    def _fav_delete(self, body: dict):
        keys = body.get("keys") or []
        if not isinstance(keys, list):
            return self._err(400, "参数错误")
        want = {(str(k.get("code")), str(k.get("date")),
                 str(k.get("pattern_name")), str(k.get("folder")))
                for k in keys if isinstance(k, dict)}
        folders, items = _read_fav_data()
        kept = [it for it in items
                if (str(it.get("code")), str(it.get("date")),
                    str(it.get("pattern_name")),
                    str(it.get("folder"))) not in want]
        removed = len(items) - len(kept)
        _write_fav_data(folders, kept)
        return self._json({"ok": True, "removed": removed})

    def _fav_folder(self, body: dict):
        name = str(body.get("name") or "").strip()
        if not name:
            return self._err(400, "收藏夹名称不能为空")
        folders, items = _read_fav_data()
        if name not in folders:
            folders.append(name)
            _write_fav_data(folders, items)
        return self._json({"ok": True, "folders": folders})

    def _fav_folder_rename(self, body: dict):
        old = str(body.get("old") or "").strip()
        new = str(body.get("new") or "").strip()
        if not old or not new:
            return self._err(400, "收藏夹名称不能为空")
        folders, items = _read_fav_data()
        if old not in folders:
            return self._err(404, "收藏夹不存在")
        if new != old and new in folders:
            return self._err(400, f"收藏夹「{new}」已存在")
        folders = [new if f == old else f for f in folders]
        for it in items:
            if it.get("folder") == old:
                it["folder"] = new
        _write_fav_data(folders, items)
        fgrades = _read_folder_grades()
        if old in fgrades:
            fgrades[new] = fgrades.pop(old)
            _write_grades(_read_grades(), fgrades)
        return self._json({"ok": True, "folders": folders})

    def _fav_folder_delete(self, body: dict):
        name = str(body.get("name") or "").strip()
        folders, items = _read_fav_data()
        if name not in folders:
            return self._err(404, "收藏夹不存在")
        if len(folders) <= 1:
            return self._err(400, "至少保留一个收藏夹")
        kept_folders = [f for f in folders if f != name]
        kept_items = [it for it in items if it.get("folder") != name]
        removed = len(items) - len(kept_items)
        _write_fav_data(kept_folders, kept_items)
        fgrades = _read_folder_grades()
        if name in fgrades:
            fgrades.pop(name, None)
            _write_grades(_read_grades(), fgrades)
        return self._json({"ok": True, "removed": removed,
                           "folders": kept_folders})

    def _fav_move(self, body: dict):
        keys = body.get("keys") or []
        folder = str(body.get("folder") or "").strip()
        if not isinstance(keys, list):
            return self._err(400, "参数错误")
        folders, items = _read_fav_data()
        if folder not in folders:
            return self._err(404, "目标收藏夹不存在")
        want = {(str(k.get("code")), str(k.get("date")),
                 str(k.get("pattern_name")), str(k.get("folder")))
                for k in keys if isinstance(k, dict)}
        moved = 0
        for it in items:
            key = (str(it.get("code")), str(it.get("date")),
                   str(it.get("pattern_name")), str(it.get("folder")))
            if key in want and it.get("folder") != folder:
                it["folder"] = folder
                moved += 1
        _write_fav_data(folders, items)
        return self._json({"ok": True, "moved": moved, "folders": folders})

    # ---- 条件保存 ----
    def _pattern_save(self, body: dict):
        spec = body.get("pattern")
        if not isinstance(spec, dict):
            return self._err(400, "条件格式错误")
        try:
            CompiledPattern(spec)
        except PatternError as e:
            return self._err(400, f"条件有误：{e}")
        name = str(body.get("name") or spec.get("name") or "").strip()
        if not name:
            return self._err(400, "请填写条件名称")
        spec = dict(spec)
        spec["name"] = name
        spec["fav_folder"] = str(body.get("fav_folder") or DEFAULT_FAV_FOLDER)
        if body.get("description") is not None:
            spec["description"] = str(body.get("description"))
        if body.get("interpret") is not None:
            spec["interpret"] = str(body.get("interpret"))
        d = _load_patterns_file()
        d[name] = spec
        _save_patterns_file(d)
        return self._json({"ok": True, "presets": d})

    def _pattern_delete(self, body: dict):
        name = str(body.get("name") or "").strip()
        if not name:
            return self._err(400, "缺少条件名称")
        d = _load_patterns_file()
        if name not in d:
            return self._err(404, "条件不存在")
        d.pop(name, None)
        _save_patterns_file(d)
        return self._json({"ok": True, "presets": d})

    # ---- 数据导入 ----
    def _data_import(self, body: dict):
        payload = body.get("data") if isinstance(body.get("data"),
                                                  dict) else body
        if not isinstance(payload, dict):
            return self._err(400, "文件格式不正确")
        imported = {"favorites": 0, "patterns": 0, "plans": 0}
        fav = payload.get("favorites")
        if isinstance(fav, dict):
            folders = [str(x) for x in (fav.get("folders") or [])]
            items = [x for x in (fav.get("items") or []) if isinstance(x, dict)]
            if folders:
                _write_fav_data(folders, items)
                imported["favorites"] = len(items)
        pats = payload.get("patterns")
        if isinstance(pats, dict):
            d = _load_patterns_file()
            d.update({str(k): v for k, v in pats.items()
                      if isinstance(v, dict)})
            _save_patterns_file(d)
            imported["patterns"] = len(pats)
        incoming_plans = payload.get("plans")
        if isinstance(incoming_plans, dict):
            plans = _load_plans_file()
            cnt = 0
            for key in ("folder_plans", "stock_plans", "progress"):
                val = incoming_plans.get(key)
                if isinstance(val, dict):
                    for k, v in val.items():
                        if isinstance(v, dict):
                            plans[key][str(k)] = v
                            cnt += 1
            _save_plans_file(plans)
            imported["plans"] = cnt
        if not any(imported.values()):
            return self._err(400, "文件中没有可导入的收藏、条件或操作")
        return self._json({"ok": True, "imported": imported,
                           "folders": _read_fav_data()[0]})


def main():
    parser = argparse.ArgumentParser(description="K线形态选股器 手机版服务端")
    parser.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int,
                        default=int(os.environ.get("PORT", "8080")))
    parser.add_argument("--password", default="",
                        help="访问密码（等同环境变量 KLINE_WEB_PASSWORD）")
    args = parser.parse_args()
    if args.password:
        os.environ["KLINE_WEB_PASSWORD"] = args.password
    pwd = _password()
    if not os.environ.get("KLINE_WEB_PASSWORD"):
        print(f"手机版访问密码：{pwd}")
        print(f"（已保存到 {PASSWORD_FILE}，可用环境变量 KLINE_WEB_PASSWORD 覆盖）")
    print(f"手机版已启动：http://{args.host}:{args.port}")
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    httpd.daemon_threads = True
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        _flush_train_raw()   # 服务退出前把未落盘的训练进度刷到磁盘
        httpd.server_close()


if __name__ == "__main__":
    main()
