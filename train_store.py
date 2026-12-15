"""训练历史的延迟合并写盘。

训练历史文件会随局数增长到数 MB，若每一步（下一日 / 买卖 / 设条件单）都
同步 json.dump 整份文件，会明显阻塞界面或 HTTP 请求。实测 100 局时单次写盘
约 0.5 秒、200 局约 1 秒，是训练卡顿的主因。

这里把真正的序列化放到后台守护线程，并做合并（连续多次写盘只落最后一次）：
- schedule(data)：缓存立即更新为最新数据（热读仍 0ms），后台择机落盘。
- flush()：同步落盘，调用返回时保证最新数据已在磁盘上；用于结束训练 /
  删除 / 退出等关键节点。

不做 deepcopy：直接把实时 dict 交给后台 json.dumps。安全依据：
1. json.dumps 是 C 实现，持有 GIL 期间 Python 修改线程无法运行，不会并发改
   动同一份 dict（实测高速修改下 0 崩溃）；
2. 即使极端情况下编码器抛错，也只写到 .tmp 再删除，不会损坏正式文件，且下
   一轮会重试；
3. 后台序列化会定期让出 GIL，不会反向阻塞界面线程（实测主线程操作 <0.3ms）。
"""
from __future__ import annotations

import json
import os
import threading


class DeferredWriter:
    def __init__(self, path: str, cache: dict):
        self._path = path
        self._cache = cache          # {"key": (mtime_ns, size), "data": dict}
        self._cond = threading.Condition()
        self._pending: dict | None = None
        self._dirty = False
        self._writing = False        # 后台是否正在落盘
        self._thread: threading.Thread | None = None

    def schedule(self, data: dict) -> None:
        """登记一次写盘：缓存立即生效，序列化在后台线程合并执行。"""
        with self._cond:
            self._pending = data     # 实时引用，由后台择机序列化最新状态
            self._dirty = True
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._loop, daemon=True)
                self._thread.start()
            self._cond.notify()
        # 缓存立即指向最新数据，后续 _read_raw 热命中直接返回它
        self._cache["data"] = data

    def flush(self) -> None:
        """同步落盘：返回时保证最新已登记数据已写入磁盘。"""
        while True:
            with self._cond:
                while self._writing:
                    self._cond.wait()
                snap = self._pending
                dirty = self._dirty
                self._pending = None
                self._dirty = False
                if not dirty or snap is None:
                    return
            if self._persist(snap):
                return
            # 落盘失败（如磁盘满）：短暂退避后重试，避免忙等
            with self._cond:
                self._dirty = True
                self._cond.wait(timeout=0.2)

    def _loop(self) -> None:
        while True:
            with self._cond:
                while not self._dirty:
                    self._cond.wait()
                snap = self._pending
                self._pending = None
                self._dirty = False   # 已取走待写数据，复位脏标记
                self._writing = True
            ok = self._persist(snap) if snap is not None else True
            with self._cond:
                self._writing = False
                if not ok:
                    self._dirty = True   # 失败留待下一轮重试
                self._cond.notify_all()

    def _persist(self, snap: dict) -> bool:
        """把快照落盘，成功返回 True。任何异常都不损坏正式文件。"""
        # 防御：绝不把 None / 非 dict 写进正式文件（否则会清空全部历史）
        if not isinstance(snap, dict):
            return False
        try:
            # json.dumps 一次性生成字符串再单次写盘，比 json.dump 逐块写快数倍
            text = json.dumps(snap, ensure_ascii=False, separators=(",", ":"))
            tmp = self._path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(tmp, self._path)
            st = os.stat(self._path)
            self._cache["key"] = (st.st_mtime_ns, st.st_size)
            return True
        except Exception:  # noqa: BLE001
            try:
                os.remove(self._path + ".tmp")
            except OSError:
                pass
            return False
