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
import secrets
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import data
from dsl import (CompiledPattern, PatternError, date_positions, df_to_arrays,
                 match_at, trading_days_in_range)

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
SETTINGS_FILE = os.path.join(data.app_data_dir(), "web_settings.json")
PASSWORD_FILE = os.path.join(data.app_data_dir(), "web_password.txt")
FAVORITES_FILE = os.path.join(data.app_data_dir(), "favorites.json")
PATTERNS_FILE = os.path.join(data.app_data_dir(), "patterns.json")

DEFAULT_FAV_FOLDER = "默认收藏夹"
REVEAL_AFTER_BARS = 5        # 与电脑版 chart.REVEAL_AFTER_BARS 保持一致
PRE_BARS = 220               # 手机端只下发命中日前后一段，控制传输体积
MAX_MATCHES = 5000
COOKIE_NAME = "kp_session"
SESSION_DAYS = 7

_state_lock = threading.Lock()
_init_lock = threading.Lock()
_settings: dict | None = None
_login_fails: dict = {}       # ip -> [失败次数, 解禁时间]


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


def _read_fav_data():
    """返回 (folders, items)，兼容电脑版的旧格式。"""
    try:
        with open(FAVORITES_FILE, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:  # noqa: BLE001
        d = None
    if isinstance(d, list):
        items = [dict(x, folder=DEFAULT_FAV_FOLDER) for x in d
                 if isinstance(x, dict)]
        return [DEFAULT_FAV_FOLDER], items
    if isinstance(d, dict):
        folders = [str(x) for x in (d.get("folders") or [])]
        items = [x for x in (d.get("items") or []) if isinstance(x, dict)]
        for it in items:
            it.setdefault("folder", DEFAULT_FAV_FOLDER)
            if it["folder"] not in folders:
                folders.append(it["folder"])
        if not folders:
            folders = [DEFAULT_FAV_FOLDER]
        return folders, items
    return [DEFAULT_FAV_FOLDER], []


def _write_fav_data(folders: list, items: list):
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
        self.thread = threading.Thread(target=self._run, daemon=True)

    def stop(self):
        self._stop = True

    def snapshot(self, since: int = 0) -> dict:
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

    def _fetch(self, stock: dict, beg: str, end: str):
        df = data.fetch_kline(stock["code"], beg, end, force=self.force)
        df = data.ensure_today_bar(df, stock["code"], end)
        return stock, data.add_ma(df)

    def _run(self):
        try:
            self._run_inner()
        except Exception as e:  # noqa: BLE001
            self._set(error=str(e), running=False, status_text="筛选失败")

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
        fetch_end = datetime.now().strftime("%Y%m%d")
        self._set(status_text=f"开始筛选 {total} 只股票（数据起始 {beg}）…")

        pool = ThreadPoolExecutor(max_workers=8)
        futures = {pool.submit(self._fetch, s, beg, fetch_end): s
                   for s in stocks}
        fail = fallback = no_today = 0
        for fut in as_completed(futures):
            if self._stop:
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
            if df.attrs.get("source") in ("tencent", "sina"):
                fallback += 1
            with self.lock:
                self.done += 1
                self.status_text = f"筛选中：{stock['name']}"
            if df.empty:
                continue
            arrays = df_to_arrays(df)
            pos = date_positions(arrays["dates"])
            if (self.end == datetime.now().strftime("%Y-%m-%d")
                    and self.end not in pos):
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
        if self._stop:
            pool.shutdown(wait=False, cancel_futures=True)
            with self.lock:
                if len(self.matches) < MAX_MATCHES:
                    self.status_text = "已停止"
                self.running = False
        else:
            pool.shutdown(wait=True)
            notes = []
            if (self.end == datetime.now().strftime("%Y-%m-%d")
                    and data.market_is_open()):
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


def _register_job(job: ScreenJob) -> ScreenJob:
    with _jobs_lock:
        _jobs[job.id] = job
        if len(_jobs) > 8:
            finished = [j for j in _jobs.values() if not j.running]
            for j in finished[:len(_jobs) - 8]:
                _jobs.pop(j.id, None)
    job.thread.start()
    return job


def _get_job(job_id: str) -> ScreenJob | None:
    with _jobs_lock:
        return _jobs.get(job_id)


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


def _kline_payload(code: str, name: str, date: str) -> dict:
    df = data.fetch_kline(code, "19900101", datetime.now().strftime("%Y%m%d"))
    df = data.ensure_today_bar(df, code, datetime.now().strftime("%Y%m%d"))
    if df is None or df.empty:
        raise RuntimeError("没有取到K线数据")
    df = data.add_ma(df)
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
        "open": _num_list(d["open"]),
        "high": _num_list(d["high"]),
        "low": _num_list(d["low"]),
        "close": _num_list(d["close"]),
        "volume": _num_list(d["volume"], 0),
        "pct": _num_list(d["pct"], 2) if "pct" in d.columns else [],
        "turnover": _num_list(d["turnover"], 2) if "turnover" in d.columns else [],
    }
    for w in (5, 10, 20, 30):
        out[f"ma{w}"] = _num_list(d[f"ma{w}"])
    return out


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
        if path == "/api/meta":
            if self._need_auth():
                return
            folders, _items = _read_fav_data()
            return self._json({
                "today": datetime.now().strftime("%Y-%m-%d"),
                "presets": _load_patterns_file(),
                "folders": folders,
                "reveal_after": REVEAL_AFTER_BARS,
            })
        if path == "/api/screen":
            if self._need_auth():
                return
            q = parse_qs(url.query)
            job = _get_job((q.get("job") or [""])[0])
            if job is None:
                return self._err(404, "任务不存在或已过期")
            try:
                since = int((q.get("since") or ["0"])[0])
            except ValueError:
                since = 0
            return self._json(job.snapshot(since))
        if path == "/api/kline":
            if self._need_auth():
                return
            q = parse_qs(url.query)
            code = (q.get("code") or [""])[0].strip()
            name = (q.get("name") or [""])[0].strip()
            date = (q.get("date") or [""])[0].strip()
            if not code or not date:
                return self._err(400, "缺少代码或日期")
            try:
                return self._json(_kline_payload(code, name or code, date))
            except Exception as e:  # noqa: BLE001
                return self._err(502, f"K线获取失败：{e}")
        if path == "/api/favorites":
            if self._need_auth():
                return
            folders, items = _read_fav_data()
            return self._json({"folders": folders, "items": items})
        return self._err(404, "页面不存在")

    def do_POST(self):  # noqa: N802
        url = urlparse(self.path)
        path = url.path
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > 2 * 1024 * 1024:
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
        if path == "/api/screen/stop":
            job = _get_job(str(body.get("job") or ""))
            if job is not None:
                job.stop()
            return self._json({"ok": True})
        if path == "/api/favorites/add":
            return self._fav_add(body)
        if path == "/api/favorites/delete":
            return self._fav_delete(body)
        if path == "/api/favorites/folder":
            return self._fav_folder(body)
        if path == "/api/patterns/save":
            return self._pattern_save(body)
        return self._err(404, "接口不存在")

    # ---- 静态文件 ----
    def _static(self, rel: str):
        rel = rel.replace("\\", "/").lstrip("/")
        full = os.path.realpath(os.path.join(WEB_DIR, rel))
        if not full.startswith(os.path.realpath(WEB_DIR) + os.sep):
            return self._err(404, "页面不存在")
        if not os.path.isfile(full):
            return self._err(404, "页面不存在")
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in (
                "application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        try:
            with open(full, "rb") as f:
                body = f.read()
        except OSError:
            return self._err(404, "页面不存在")
        cache = "no-cache" if rel.endswith((".html", ".js", ".css")) else "max-age=3600"
        self._send(200, body, ctype, {"Cache-Control": cache})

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
        job = _register_job(ScreenJob(pool, start, end, pattern,
                                      bool(body.get("force"))))
        return self._json({"job": job.id})

    # ---- 收藏夹 ----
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
        httpd.server_close()


if __name__ == "__main__":
    main()
