"""K线形态选股器 主界面。

用法：
  1. 用自然语言描述形态，点「① 条件梳理（AI）」；或直接在下方编辑条件 JSON。
  2. 选择日期范围和股票池，点「开始筛选」。
  3. 双击结果行，或用 ↑/↓/PgUp/PgDn 切换个股；右侧显示截至命中日的K线。
  4. 滚轮缩放、左键拖动平移；空格=揭示下一日，Shift+空格=回退一日。
"""
from __future__ import annotations

import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta

from PySide6.QtCore import (QBuffer, QByteArray, QDate, QEvent, QIODevice,
                            QObject, QPointF, QSettings, QStandardPaths, Qt,
                            QThread, QTimer, QUrl, Signal)
from PySide6.QtGui import (QAction, QActionGroup, QColor, QDesktopServices,
                           QFont, QIcon, QKeyEvent, QKeySequence, QPainter,
                           QPen, QPixmap, QPolygonF)
from PySide6.QtWidgets import (QApplication, QButtonGroup, QCheckBox,
                               QColorDialog, QComboBox, QDateEdit,
                               QDialog, QDialogButtonBox, QFileDialog,
                               QFontComboBox, QFrame, QGridLayout,
                               QGroupBox, QHBoxLayout, QHeaderView,
                               QInputDialog, QLabel, QLineEdit,
                               QMainWindow, QMenu, QMessageBox,
                               QPlainTextEdit, QDoubleSpinBox, QProgressBar,
                               QProgressDialog, QPushButton, QScrollArea,
                               QSpinBox, QSplitter, QTabWidget,
                               QTableWidget, QTableWidgetItem, QVBoxLayout,
                               QWidget)

import data
from chart import DRAW_COLORS, KLineChart, REVEAL_AFTER_BARS
from deepseek_client import (AI_PRESETS, API_URL, DEFAULT_MODEL, fix_pattern,
                             generate_pattern, interpret_description,
                             normalize_url, organize_stats_requirement,
                             run_statistics, sanitize_key)
from dsl import CompiledPattern, PatternError
from screener import ScreenerThread
from theme import (ACCENTS, DEFAULT_ACCENT, DEFAULT_DENSITY, DEFAULT_THEME,
                   DENSITY, THEMES, build_qss)

PATTERNS_FILE = os.path.join(data.app_data_dir(), "patterns.json")
FAVORITES_FILE = os.path.join(data.app_data_dir(), "favorites.json")
RATINGS_FILE = os.path.join(data.app_data_dir(), "ratings.json")
GRADES_FILE = os.path.join(data.app_data_dir(), "grades.json")

# AI 统计：单只样本采集的K线窗口与样本上限，控制 token 用量
STATS_PRE_BARS = 3        # 命中日前回看根数
STATS_FWD_BARS = 8       # 命中日后前瞻根数
STATS_MAX_SAMPLES = 80   # 参与统计的最大样本数（超出取前 N 只并提示）

# 可叠加的指数（代码, 名称, 东财 secid）
INDEX_LIST = [
    ("000001", "上证指数", "1.000001"),
    ("399001", "深证成指", "0.399001"),
    ("399006", "创业板指", "0.399006"),
    ("000300", "沪深300", "1.000300"),
    ("000905", "中证500", "1.000905"),
    ("000688", "科创50", "1.000688"),
]

DEFAULT_FAV_FOLDER = "默认收藏夹"
PALETTE_VERSION = "2"   # 配色版本：升级时一次性套用新的柔和默认色


def _drawings_dir() -> str:
    d = os.path.join(data.app_data_dir(), "drawings")
    os.makedirs(d, exist_ok=True)
    return d


def _drawings_path(code: str) -> str:
    return os.path.join(_drawings_dir(), f"{code}.json")


def _load_drawings(code: str) -> list:
    try:
        with open(_drawings_path(code), encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return []


def _save_drawings(code: str, drawings: list):
    try:
        with open(_drawings_path(code), "w", encoding="utf-8") as f:
            json.dump(drawings, f, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        pass


def _read_fav_data():
    """返回 (folders, items)。兼容旧的纯列表格式。"""
    try:
        with open(FAVORITES_FILE, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:  # noqa: BLE001
        d = None
    if isinstance(d, list):  # 旧格式：只有条目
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
    _ensure_uids(items)
    try:
        with open(FAVORITES_FILE, "w", encoding="utf-8") as f:
            json.dump({"folders": folders, "items": items}, f,
                      ensure_ascii=False, indent=2)
    except Exception:  # noqa: BLE001
        pass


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


def _read_fav_data_with_uid():
    """读收藏并自动补齐 UID。返回 (folders, items)。"""
    folders, items = _read_fav_data()
    if _ensure_uids(items):
        _write_fav_data(folders, items)
    return folders, items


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


# 评级颜色（QSS 用十六进制）
GRADE_COLORS = {
    "A": "#1f9d55",
    "B": "#2a84b5",
    "C": "#d0a020",
    "D": "#c06020",
    "E": "#b03030",
    "F": "#707070",
}


def _grade_by_uid(uid: str, ratings: dict) -> str:
    """按 UID 取评级（已做大写归一）。"""
    if not uid:
        return ""
    g = str(ratings.get(uid, "")).strip().upper()
    return g if g in ("A", "B", "C", "D", "E", "F") else ""


def _resolve_item_grade(item: dict, ratings: dict, folder_grades: dict,
                        grades: dict) -> str:
    """确定某收藏条目的评级（若绑定了等级标准则优先）。"""
    uid = str(item.get("uid") or "")
    # 1. 收藏夹指定的等级标准覆盖 pattern_name
    folder = str(item.get("folder") or "")
    pat = folder_grades.get(folder)
    if not pat:
        pat = str(item.get("pattern_name") or "")
    scheme = grades.get(pat) if pat else None
    # 目前电脑端按 UID 直接取评级，等级标准暂只用于管理/展示
    return _grade_by_uid(uid, ratings)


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


DEFAULT_DSL = {
    "name": "阳包阴",
    "rules": [
        {"offset": -1, "expr": "close < open"},
        {"offset": 0, "expr": "close > open and close >= ref(open,-1) and open <= ref(close,-1)"},
    ],
}


def _ensure_check_png() -> str:
    """生成白色对勾图标（16×16），供 QSS 的勾选框使用。"""
    path = os.path.join(data.app_data_dir(), "check16.png")
    if os.path.exists(path):
        return path.replace("\\", "/")
    try:
        pm = QPixmap(16, 16)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing, True)
        pen = QPen(QColor("#ffffff"))
        pen.setWidthF(2.2)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        p.setPen(pen)
        p.drawPolyline(QPolygonF([QPointF(3.6, 8.3), QPointF(6.8, 11.5),
                                  QPointF(12.4, 4.4)]))
        p.end()
        if not pm.save(path, "PNG"):
            return ""
    except Exception:  # noqa: BLE001
        return ""
    return path.replace("\\", "/")


class FoldGroup(QGroupBox):
    """点击标题即可折叠/展开正文的分组框（▶ 折叠 / ▼ 展开）。"""

    def __init__(self, title: str, settings=None, key: str = "", parent=None):
        super().__init__(title, parent)
        self._base = title
        self._folded = False
        self._restore = None    # 展开后恢复特殊控件的可见性
        self._on_fold = None    # 折叠状态变化回调（用于调整布局 stretch）
        self._settings, self._key = settings, key
        self.setToolTip("点击标题可折叠 / 展开此区域")

    def mousePressEvent(self, e):
        # 标题区（顶部窄条）点击切换折叠，正文区域的点击不受影响
        if e.button() == Qt.LeftButton and e.position().y() <= 26:
            self.set_folded(not self._folded)
        super().mousePressEvent(e)

    def set_folded(self, folded: bool):
        self._folded = bool(folded)
        self.setTitle(("▶ " if folded else "▼ ") + self._base)
        lay = self.layout()
        if lay is not None:
            for i in range(lay.count()):
                self._show_item(lay.itemAt(i), not folded)
        if not folded and self._restore:
            self._restore()
        if self._on_fold:
            self._on_fold(self._folded)
        if self._settings is not None and self._key:
            self._settings.setValue(self._key, 1 if folded else 0)

    @staticmethod
    def _show_item(item, on: bool):
        w = item.widget()
        if w is not None:
            w.setVisible(on)
        else:
            lay = item.layout()
            if lay is not None:
                for j in range(lay.count()):
                    FoldGroup._show_item(lay.itemAt(j), on)


class FavFolderDialog(QDialog):
    """收藏前选择目标收藏夹，可直接新建。"""

    def __init__(self, folders: list, default: str, title: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("选择收藏夹")
        self.setMinimumWidth(320)
        self._folders = list(folders)
        v = QVBoxLayout(self)
        v.addWidget(QLabel(title))
        row = QHBoxLayout()
        self.cb = QComboBox()
        self.cb.addItems(self._folders)
        if default in self._folders:
            self.cb.setCurrentText(default)
        btn_new = QPushButton("新建…")
        btn_new.clicked.connect(self._new_folder)
        row.addWidget(self.cb, stretch=1)
        row.addWidget(btn_new)
        v.addLayout(row)
        self.ck_remember = QCheckBox("记住选择，下次不再询问")
        v.addWidget(self.ck_remember)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setText("收藏到此")
        bb.button(QDialogButtonBox.Cancel).setText("取消")
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)

    def _new_folder(self):
        name, ok = QInputDialog.getText(self, "新建收藏夹", "收藏夹名称：")
        name = (name or "").strip()
        if not ok or not name:
            return
        if name not in self._folders:
            self._folders.append(name)
            self.cb.addItem(name)
        self.cb.setCurrentText(name)

    def folder(self) -> str:
        return self.cb.currentText()


class GradeSchemeDialog(QDialog):
    """等级标准管理：选股条件 → 标准名称 + A-F 依据。"""

    def __init__(self, presets: list, grades: dict, patterns: dict,
                 items_with_pnames: set, parent=None):
        super().__init__(parent)
        self.setWindowTitle("等级标准管理")
        self.setMinimumWidth(560)
        self.resize(640, 520)
        self._grades = grades          # {pat: {name, reqs:{A-F}}}
        self._current = ""
        self._reqs = {}
        self._name_edit = None
        self._req_edits = {}

        root = QHBoxLayout(self)
        # 左侧：选股条件列表
        v1 = QVBoxLayout()
        v1.addWidget(QLabel("选股条件"))
        self.list_cb = QComboBox()
        self.list_cb.setEditable(False)
        self._reload_combos(presets, patterns, items_with_pnames)
        self.list_cb.currentTextChanged.connect(self._on_pat_selected)
        v1.addWidget(self.list_cb, stretch=1)
        # "新增条件"选项后的输入框
        self.ed_new = QLineEdit()
        self.ed_new.setPlaceholderText("在此输入新的选股条件名称…")
        self.ed_new.hide()
        v1.addWidget(self.ed_new)
        row_btns = QHBoxLayout()
        self.btn_save = QPushButton("保存标准")
        self.btn_save.clicked.connect(self._save)
        self.btn_del = QPushButton("删除标准")
        self.btn_del.setStyleSheet("QPushButton { color: #c03030; }")
        self.btn_del.clicked.connect(self._delete)
        row_btns.addWidget(self.btn_save)
        row_btns.addWidget(self.btn_del)
        v1.addLayout(row_btns)
        root.addLayout(v1, stretch=1)

        # 右侧：标准名称 + A-F 依据
        right = QVBoxLayout()
        right.addWidget(QLabel("标准名称"))
        self._name_edit = QLineEdit()
        self._name_edit.setPlaceholderText("例如：趋势强度评级")
        right.addWidget(self._name_edit)
        right.addWidget(QLabel("各级评级依据（留空表示不适用）"))
        grid = QGridLayout()
        grid.addWidget(QLabel("等级"), 0, 0)
        grid.addWidget(QLabel("依据"), 0, 1)
        self._req_edits = {}
        for i, g in enumerate("ABCDEF", start=1):
            lbl = QLabel(f"{g}")
            color = GRADE_COLORS.get(g, "#888")
            lbl.setStyleSheet(f"color: {color}; font-weight: bold;")
            edit = QLineEdit()
            edit.setPlaceholderText(f"{g} 级评级依据")
            self._req_edits[g] = edit
            grid.addWidget(lbl, i, 0)
            grid.addWidget(edit, i, 1)
        right.addLayout(grid, stretch=1)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setText("关闭")
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        right.addWidget(bb)
        root.addLayout(right, stretch=2)

        self._on_pat_selected(self.list_cb.currentText())

    def _reload_combos(self, presets: list, patterns: dict, pnames: set):
        """重建选股条件下拉：presets + grades 键 + patterns 键 + 收藏中出现的名称 + 自定义 + 新增入口。"""
        seen = []
        for src in (presets, list(self._grades.keys()),
                    list(patterns.keys()), list(pnames)):
            for s in src:
                s = str(s or "").strip()
                if s and s not in seen:
                    seen.append(s)
        seen.append("自定义条件")
        seen.append("＋ 新增选股条件…")
        self.list_cb.blockSignals(True)
        self.list_cb.clear()
        self.list_cb.addItems(seen)
        self.list_cb.blockSignals(False)

    def _on_pat_selected(self, text: str):
        is_new = text == "＋ 新增选股条件…"
        self.ed_new.setVisible(is_new)
        if is_new:
            self.ed_new.setFocus()
            self.ed_new.selectAll()
            self._current = ""
            self._fill_form("自定义条件", {})
            self.btn_del.setEnabled(False)
            return
        self._current = text
        scheme = self._grades.get(text, {})
        self._fill_form(text, scheme)
        self.btn_del.setEnabled(bool(scheme))

    def _fill_form(self, default_name: str, scheme: dict):
        self._name_edit.blockSignals(True)
        n = str(scheme.get("name") or "").strip() or default_name + "等级"
        self._name_edit.setText(n)
        self._name_edit.blockSignals(False)
        reqs = scheme.get("reqs") if isinstance(scheme.get("reqs"), dict) else {}
        for g, edit in self._req_edits.items():
            edit.blockSignals(True)
            edit.setText(str(reqs.get(g) or ""))
            edit.blockSignals(False)

    def _save(self):
        pat = self._current
        if not pat and self.ed_new.isVisible():
            pat = self.ed_new.text().strip()
            if not pat:
                QMessageBox.information(self, "等级标准", "请输入新的选股条件名称")
                return
        if not pat:
            QMessageBox.information(self, "等级标准", "请先选择一个选股条件")
            return
        name = self._name_edit.text().strip() or (pat + "等级")
        reqs = {g: edit.text().strip() for g, edit in self._req_edits.items()}
        self._grades[pat] = {"name": name, "reqs": reqs}
        # 把 grades 里已有的 pat 重新加到下拉顶部，方便连续编辑
        self._current = pat
        if self.ed_new.isVisible() and pat not in [self.list_cb.itemText(i)
                                                    for i in range(self.list_cb.count())]:
            self.list_cb.blockSignals(True)
            # 倒数第二项是 "自定义条件"，最末是 "新增…"
            idx = self.list_cb.count() - 2
            self.list_cb.insertItem(idx, pat)
            self.list_cb.setCurrentText(pat)
            self.list_cb.blockSignals(False)
            self.ed_new.hide()
        self.btn_del.setEnabled(True)
        self.parent().statusBar().showMessage(f"已保存等级标准：{pat}")

    def _delete(self):
        pat = self._current
        if not pat or pat not in self._grades:
            return
        ret = QMessageBox.question(
            self, "删除等级标准",
            f"删除「{pat}」的等级标准？\n（使用此标准的收藏夹将自动清空绑定）",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if ret != QMessageBox.Yes:
            return
        self._grades.pop(pat, None)
        self.btn_del.setEnabled(False)
        self.parent().statusBar().showMessage(f"已删除等级标准：{pat}")

    def result_grades(self) -> dict:
        return dict(self._grades)


class FolderGradeDialog(QDialog):
    """给收藏夹指定评价标准。"""

    def __init__(self, folder: str, grades: dict, current_pat: str,
                 folders: list, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"「{folder}」评价标准")
        self.setMinimumWidth(360)
        self._folder = folder
        v = QVBoxLayout(self)
        v.addWidget(QLabel(f"收藏夹「{folder}」当前使用："))
        self.cb = QComboBox()
        self.cb.addItem("（不指定，按各条目自己的选股条件）", "")
        for pat in grades:
            self.cb.addItem(pat, pat)
        if current_pat:
            idx = self.cb.findData(current_pat)
            if idx >= 0:
                self.cb.setCurrentIndex(idx)
        v.addWidget(self.cb)
        hint = QLabel("指定后，该收藏夹内所有收藏条目在 K 线界面评级时会按此标准统一；"
                      "未指定时按条目各自的选股条件匹配。")
        hint.setWordWrap(True)
        hint.setStyleSheet("color: #888;")
        v.addWidget(hint)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)

    def selected_pat(self) -> str:
        return self.cb.currentData() or ""


class ColorSchemeDialog(QDialog):
    """K线配色：涨跌色、均线色、各类划线色、盈亏比区三区色。"""

    def __init__(self, up: str, down: str, ma_pairs: list,
                 draw_colors: dict, rr_colors: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("K线配色")
        self.setMinimumWidth(400)
        self._colors: dict = {"up": up, "down": down}
        self._buttons: dict = {}
        v = QVBoxLayout(self)
        tip = QLabel("点击右侧色块修改颜色。新画的线立即使用新颜色；"
                     "勾选下方选项可同步修改当前选中的标注。")
        tip.setWordWrap(True)
        v.addWidget(tip)

        self._add_section(v, "涨跌颜色",
                          [("up", "上涨 K 线", up), ("down", "下跌 K 线", down)])
        self._add_section(v, "均线颜色",
                          [(f"ma:{p}", f"MA{p}", c) for p, c in ma_pairs])
        self._add_section(v, "划线颜色", [
            ("line", "直线", draw_colors.get("line", "#d99a5e")),
            ("hline", "水平线", draw_colors.get("hline", "#94c47a")),
            ("ray", "射线", draw_colors.get("ray", "#59b8c4")),
            ("percent", "百分位线", draw_colors.get("percent", "#c58fd6")),
            ("fib", "黄金分割线", draw_colors.get("fib", "#e6c07b")),
            ("rr", "盈亏比区外框", draw_colors.get("rr", "#aeb6c4")),
            ("text", "文字标注", draw_colors.get("text", DRAW_COLORS["text"])),
        ])
        self._add_section(v, "盈亏比区颜色", [
            ("profit_color", "盈利区域",
             rr_colors.get("profit_color", "#35a583")),
            ("loss_color", "亏损区域",
             rr_colors.get("loss_color", "#d1646d")),
            ("entry_color", "建仓区域",
             rr_colors.get("entry_color", "#d6a62e")),
        ])

        self.ck_apply = QCheckBox("同时应用到当前选中的标注")
        self.ck_apply.setChecked(True)
        v.addWidget(self.ck_apply)

        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setText("应用")
        bb.button(QDialogButtonBox.Cancel).setText("取消")
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)

    def _add_section(self, parent_layout, title: str,
                     items: list[tuple[str, str, str]]):
        box = QGroupBox(title)
        grid = QGridLayout(box)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(6)
        for row, (key, label, color) in enumerate(items):
            grid.addWidget(QLabel(label), row, 0)
            btn = QPushButton()
            btn.setFixedSize(64, 22)
            btn.setCursor(Qt.PointingHandCursor)
            btn.clicked.connect(lambda _c=False, k=key: self._pick(k))
            grid.addWidget(btn, row, 1)
            grid.setColumnStretch(2, 1)
            self._colors[key] = color
            self._buttons[key] = btn
            self._update_button(key)
        parent_layout.addWidget(box)

    def _update_button(self, key: str):
        btn = self._buttons.get(key)
        color = self._colors.get(key, "#888888")
        if btn is not None:
            btn.setStyleSheet(
                f"background:{color};border:1px solid #6b7280;"
                f"border-radius:4px;")

    def _pick(self, key: str):
        color = QColorDialog.getColor(QColor(self._colors.get(key, "#888888")),
                                      self, "选择颜色")
        if color.isValid():
            self._colors[key] = color.name()
            self._update_button(key)

    def result_colors(self) -> dict:
        return dict(self._colors)

    def apply_selected(self) -> bool:
        return self.ck_apply.isChecked()


class MaConfigDialog(QDialog):
    """均线周期与颜色设置。"""

    DEFAULT_COLORS = ["#d09a3c", "#3f86c4", "#9254b5", "#2a8a96",
                      "#b5504f", "#4d8f4f", "#b5732a", "#55606e"]

    def __init__(self, periods: list, colors: list, width: float = 1.2,
                 parent=None):
        super().__init__(parent)
        self.setWindowTitle("均线设置")
        self.setMinimumWidth(360)
        v = QVBoxLayout(self)
        v.addWidget(QLabel("设置均线周期（日线），可增删多条；颜色可点击修改。"))
        row_w = QHBoxLayout()
        row_w.addWidget(QLabel("均线线宽"))
        self.sp_width = QDoubleSpinBox()
        self.sp_width.setRange(0.8, 6.0)
        self.sp_width.setSingleStep(0.5)
        self.sp_width.setDecimals(1)
        self.sp_width.setValue(float(width))
        row_w.addWidget(self.sp_width)
        row_w.addStretch(1)
        v.addLayout(row_w)
        self._rows: list = []   # (spin, color_btn, del_btn)
        self._grid = QGridLayout()
        self._grid.addWidget(QLabel("周期"), 0, 0)
        self._grid.addWidget(QLabel("颜色"), 0, 1)
        v.addLayout(self._grid)
        # 用现有配置填充，不足默认补一条
        items = list(zip(periods, colors)) if periods else [(5, self.DEFAULT_COLORS[0])]
        for p, c in items:
            self._add_row(p, c)
        if not items:
            self._add_row(5, self.DEFAULT_COLORS[0])
        row = QHBoxLayout()
        btn_add = QPushButton("＋ 新增均线")
        btn_add.clicked.connect(lambda: self._add_row(
            5, self.DEFAULT_COLORS[len(self._rows) % len(self.DEFAULT_COLORS)]))
        row.addWidget(btn_add)
        row.addStretch(1)
        v.addLayout(row)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)

    def _add_row(self, period: int, color: str):
        r = len(self._rows) + 1
        sp = QSpinBox()
        sp.setRange(1, 500)
        sp.setValue(int(period))
        cb = QPushButton(color)
        cb.setStyleSheet(f"background:{color};color:#fff;")
        cb.clicked.connect(lambda _=False, b=cb: self._pick_color(b))
        db = QPushButton("删除")
        db.clicked.connect(lambda _=False, b=db: self._del_row(b))
        self._grid.addWidget(sp, r, 0)
        self._grid.addWidget(cb, r, 1)
        self._grid.addWidget(db, r, 2)
        self._rows.append((sp, cb, db))

    def _pick_color(self, btn: QPushButton):
        c = QColorDialog.getColor(QColor(btn.text()), self, "均线颜色")
        if c.isValid():
            btn.setText(c.name())
            btn.setStyleSheet(f"background:{c.name()};color:#fff;")

    def _del_row(self, btn: QPushButton):
        for i, (sp, cb, db) in enumerate(self._rows):
            if db is btn:
                sp.deleteLater()
                cb.deleteLater()
                db.deleteLater()
                self._rows.pop(i)
                return

    def result_config(self):
        periods, colors = [], []
        for sp, cb, _ in self._rows:
            periods.append(sp.value())
            colors.append(cb.text())
        return periods, colors

    def result_width(self) -> float:
        return self.sp_width.value()


class AiConfigDialog(QDialog):
    """AI 服务设置：服务商预设、接口地址、模型、API Key。"""

    def __init__(self, conf: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("AI 设置")
        self.setMinimumWidth(460)
        v = QVBoxLayout(self)
        v.addWidget(QLabel(
            "支持任何兼容 OpenAI chat/completions 协议的服务；"
            "选择预设可自动填入地址与模型，也可选「自定义」手动填写。"))
        grid = QGridLayout()
        self.cb_provider = QComboBox()
        self.cb_provider.addItems(list(AI_PRESETS.keys()))
        provider = conf.get("provider") or "DeepSeek"
        if provider in AI_PRESETS:
            self.cb_provider.setCurrentText(provider)
        else:
            self.cb_provider.setCurrentText("自定义")
        self.cb_provider.currentTextChanged.connect(self._apply_preset)
        self.ed_base = QLineEdit(conf.get("base_url") or API_URL)
        self.ed_base.setPlaceholderText(
            "https://api.deepseek.com/chat/completions（可只填到 /v1）")
        self.ed_model = QLineEdit(conf.get("model") or DEFAULT_MODEL)
        self.ed_model.setPlaceholderText("模型名称，如 deepseek-chat")
        self.ed_key = QLineEdit(conf.get("key") or "")
        self.ed_key.setEchoMode(QLineEdit.Password)
        self.ed_key.setPlaceholderText("API Key，仅保存在本机")
        grid.addWidget(QLabel("服务商"), 0, 0)
        grid.addWidget(self.cb_provider, 0, 1)
        grid.addWidget(QLabel("接口地址"), 1, 0)
        grid.addWidget(self.ed_base, 1, 1)
        grid.addWidget(QLabel("模型"), 2, 0)
        grid.addWidget(self.ed_model, 2, 1)
        grid.addWidget(QLabel("API Key"), 3, 0)
        grid.addWidget(self.ed_key, 3, 1)
        v.addLayout(grid)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)

    def _apply_preset(self, name: str):
        """切换服务商时填入对应默认地址与模型（自定义不覆盖）。"""
        base, model = AI_PRESETS.get(name, ("", ""))
        if not base:
            return
        self.ed_base.setText(base)
        self.ed_model.setText(model)

    def result_conf(self) -> dict:
        return {
            "provider": self.cb_provider.currentText(),
            "base_url": normalize_url(self.ed_base.text()),
            "model": self.ed_model.text().strip() or DEFAULT_MODEL,
            "key": sanitize_key(self.ed_key.text()),
        }


class PickCriteriaDialog(QDialog):
    """选图标准：用命名标签保存多套个人选图要求，生成公式时参考当前标签。"""

    def __init__(self, tags: dict[str, str], current: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("选图标准")
        self.resize(680, 440)
        self._tags = dict(tags)
        self._cur = current if current in self._tags else next(
            iter(self._tags), "")
        self._btns: list[QPushButton] = []

        v = QVBoxLayout(self)
        head = QHBoxLayout()
        tip = QLabel("记录个人选图要求，点「② 确认并生成公式」时会参考当前选中的标签；"
                     "不同风格可以分标签保存。")
        tip.setWordWrap(True)
        head.addWidget(tip, 1)
        self.cb_top = QCheckBox("置顶")
        self.cb_top.setToolTip("勾选后窗口始终在最前，且不影响主界面操作")
        self.cb_top.toggled.connect(self._toggle_stay_on_top)
        head.addWidget(self.cb_top, 0)
        v.addLayout(head)

        body = QHBoxLayout()
        left = QVBoxLayout()
        left.setSpacing(6)
        left.addWidget(QLabel("标签"))
        self._tag_row = QVBoxLayout()
        self._tag_row.setContentsMargins(0, 0, 0, 0)
        self._tag_row.setSpacing(4)
        self._tag_host = QWidget()
        self._tag_host.setLayout(self._tag_row)
        sc = QScrollArea()
        sc.setWidgetResizable(True)
        sc.setFixedWidth(150)
        sc.setFrameShape(QFrame.NoFrame)
        sc.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        sc.setWidget(self._tag_host)
        left.addWidget(sc, 1)
        btn_new = QPushButton("新建标签")
        btn_new.clicked.connect(self._new_tag)
        left.addWidget(btn_new)
        body.addLayout(left)

        right = QVBoxLayout()
        right.setSpacing(4)
        self.lb_name = QLabel("")
        self.lb_name.setObjectName("sub_head")
        right.addWidget(self.lb_name)
        self.ed = QPlainTextEdit()
        self.ed.setPlaceholderText(
            "示例：\n"
            "• 只做主板，排除 ST、退市风险、次新股\n"
            "• 流通市值 50–500 亿\n"
            "• 近 20 日涨幅超过 30% 的不选\n"
            "• 优先放量突破、回踩不破 5 日线")
        right.addWidget(self.ed, 1)
        body.addLayout(right, 1)
        v.addLayout(body, 1)

        hb = QHBoxLayout()
        self.btn_del = QPushButton("删除标签")
        self.btn_del.clicked.connect(self._del_tag)
        hb.addWidget(self.btn_del)
        hb.addStretch(1)
        btn_cancel = QPushButton("取消")
        btn_cancel.clicked.connect(self.reject)
        btn_ok = QPushButton("保存")
        btn_ok.setDefault(True)
        btn_ok.clicked.connect(self._on_ok)
        hb.addWidget(btn_cancel)
        hb.addWidget(btn_ok)
        v.addLayout(hb)

        self.ed.setPlainText(self._tags.get(self._cur, ""))
        self._refresh_tags()

    def _collect(self):
        if self._cur:
            self._tags[self._cur] = self.ed.toPlainText().strip()

    def _refresh_tags(self):
        while self._tag_row.count():
            item = self._tag_row.takeAt(0)
            old = item.widget()
            if old is not None:
                old.setParent(None)
                old.deleteLater()
        self._btns.clear()
        for name in self._tags:
            b = QPushButton(name)
            b.setObjectName("note_tag")
            b.setCheckable(True)
            b.setChecked(name == self._cur)
            b.setToolTip("切换到此标签")
            b.clicked.connect(lambda _=False, n=name: self._switch(n))
            self._tag_row.addWidget(b)
            self._btns.append(b)
        self._tag_row.addStretch(1)
        has = bool(self._tags)
        self.ed.setEnabled(has)
        self.btn_del.setEnabled(has)
        self.lb_name.setText(self._cur or "未选择标签（先新建一个）")

    def _switch(self, name: str):
        self._collect()
        self._cur = name
        self.ed.setPlainText(self._tags.get(name, ""))
        self._refresh_tags()

    def _new_tag(self):
        self._collect()
        name, ok = QInputDialog.getText(self, "新建标签", "标签名称：")
        name = name.strip()
        if not ok or not name:
            return
        if name in self._tags:
            QMessageBox.information(self, "提示", "已有同名标签")
            return
        self._tags[name] = ""
        self._cur = name
        self.ed.clear()
        self._refresh_tags()
        self.ed.setFocus()

    def _del_tag(self):
        if not self._cur:
            return
        if QMessageBox.question(
                self, "删除标签", f"确定删除「{self._cur}」？") != QMessageBox.Yes:
            return
        self._tags.pop(self._cur, None)
        self._cur = next(iter(self._tags), "")
        self.ed.setPlainText(self._tags.get(self._cur, ""))
        self._refresh_tags()

    def _on_ok(self):
        self._collect()
        if self._cur not in self._tags:
            self._cur = next(iter(self._tags), "")
        self.accept()

    def result_tags(self) -> tuple[dict[str, str], str]:
        return self._tags, self._cur

    def _toggle_stay_on_top(self, on: bool):
        self.setWindowFlag(Qt.WindowStaysOnTopHint, on)
        self.show()


class DeepSeekThread(QThread):
    """mode: interpret=梳理条件(纯文本) / generate=生成公式(JSON)。"""
    done = Signal(dict)
    done_text = Signal(str)
    failed = Signal(str)

    def __init__(self, api_key: str, desc: str, mode: str = "interpret",
                 confirmed: str = "", image_b64: str = "",
                 bad: str = "", error: str = "", base_url: str = "",
                 model: str = "", criteria: str = "", parent=None):
        super().__init__(parent)
        self._key, self._desc = api_key, desc
        self._mode, self._confirmed = mode, confirmed
        self._image_b64 = image_b64
        self._bad, self._error = bad, error
        self._base_url, self._model = base_url, model
        self._criteria = criteria

    def run(self):
        try:
            if self._mode == "interpret":
                self.done_text.emit(interpret_description(
                    self._key, self._desc, self._image_b64,
                    model=self._model, base_url=self._base_url))
            elif self._mode == "fix":
                self.done.emit(fix_pattern(
                    self._key, self._desc, self._bad, self._error,
                    model=self._model, base_url=self._base_url))
            else:
                self.done.emit(generate_pattern(
                    self._key, self._desc, self._confirmed, self._image_b64,
                    model=self._model, base_url=self._base_url,
                    criteria=self._criteria))
        except Exception as e:  # noqa: BLE001
            self.failed.emit(str(e))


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


class StatsThread(QThread):
    """AI 统计后台线程。

    mode: organize=整理统计要求(不采K线) / run=采集样本K线并生成统计结论。
    """
    progress = Signal(int, int, str)   # done, total, 当前股票
    done_text = Signal(str)
    failed = Signal(str)

    def __init__(self, api_key: str, mode: str, requirement: str,
                 samples: list, organized: str = "", model: str = "",
                 base_url: str = "", timeout: float = 180.0, parent=None):
        super().__init__(parent)
        self._key = api_key
        self._mode = mode
        self._requirement = requirement
        self._organized = organized
        self._samples = samples
        self._model = model
        self._base_url = base_url
        self._timeout = timeout
        self._stop = False

    def stop(self):
        self._stop = True

    def _overview(self) -> str:
        n = len(self._samples)
        if not n:
            return "样本为空"
        dates = sorted({str(s.get("date", "")) for s in self._samples
                        if s.get("date")})
        names = [f"{s.get('name') or s.get('code')}({s.get('date')})"
                 for s in self._samples[:30]]
        lines = [f"样本数：{n}"]
        if dates:
            lines.append(f"命中日范围：{dates[0]} ~ {dates[-1]}")
        lines.append("前 30 只：" + "、".join(names))
        if n > 30:
            lines.append(f"（其余 {n - 30} 只略）")
        return "\n".join(lines)

    def run(self):
        try:
            if self._mode == "organize":
                txt = organize_stats_requirement(
                    self._key, self._requirement, self._overview(),
                    model=self._model, base_url=self._base_url,
                    timeout=min(self._timeout, 60.0))
                self.done_text.emit(txt)
                return
            samples = self._samples[:STATS_MAX_SAMPLES]
            truncated = len(self._samples) > STATS_MAX_SAMPLES
            total = len(samples)
            rows = []
            done = 0
            pool = ThreadPoolExecutor(max_workers=8)
            futures = {pool.submit(_stats_bars_for, s): s for s in samples}
            for fut in as_completed(futures):
                if self._stop:
                    break
                done += 1
                s = futures[fut]
                try:
                    r = fut.result()
                except Exception:  # noqa: BLE001
                    r = None
                if r:
                    rows.append(r)
                self.progress.emit(
                    done, total, str(s.get("name") or s.get("code") or ""))
            pool.shutdown(wait=False, cancel_futures=True)
            if self._stop:
                return
            if not rows:
                raise RuntimeError(
                    "未能获取到样本K线数据，请检查网络或换个样本来源")
            note = ""
            if truncated:
                note = (f"样本共 {len(self._samples)} 只，为控制单次统计用量，"
                        f"已取前 {STATS_MAX_SAMPLES} 只参与统计。")
            data_json = json.dumps(rows, ensure_ascii=False,
                                   separators=(",", ":"))
            req = self._organized.strip() or self._requirement.strip()
            txt = run_statistics(self._key, req, data_json, note=note,
                                 model=self._model, base_url=self._base_url,
                                 timeout=self._timeout)
            self.done_text.emit(txt)
        except Exception as e:  # noqa: BLE001
            self.failed.emit(str(e))


class MinFetchThread(QThread):
    """后台拉取分钟K线。mode: min1 / min5 / trend。"""
    done = Signal(str, object, str, str, float)  # mode, df, code, date_str, prev_close
    failed = Signal(str)

    def __init__(self, code: str, mode: str, beg: str, end: str,
                 date_str: str = "", prev_close: float = 0.0, parent=None):
        super().__init__(parent)
        self._code, self._mode = code, mode
        self._beg, self._end = beg, end
        self._date_str, self._prev_close = date_str, prev_close

    def run(self):
        klt = 5 if self._mode == "min5" else 1
        try:
            # 5分钟尽量拉历史（命中日前后各 60 天），1分钟两边都只有当日
            df = data.fetch_kline_min(self._code, klt, self._beg, self._end,
                                      extend_hist=(klt >= 5))
            mode = self._mode
            if df.empty and klt == 1:  # 1分钟仅有当日，回退5分钟
                df = data.fetch_kline_min(self._code, 5, self._beg, self._end,
                                          extend_hist=True)
                if mode == "min1":
                    mode = "min5"
            if df.empty:
                self.failed.emit("分钟数据暂不可用")
                return
            self.done.emit(mode, df, self._code,
                           self._date_str, self._prev_close)
        except Exception as e:  # noqa: BLE001
            self.failed.emit(str(e))


class DayFetchThread(QThread):
    """后台拉取日K全历史，避免点击个股时阻塞界面。"""
    done = Signal(str, str, str, object)   # code, name, date, df
    failed = Signal(str, str)              # name, error

    def __init__(self, code: str, name: str, date: str, parent=None):
        super().__init__(parent)
        self._code, self._name, self._date = code, name, date

    def run(self):
        try:
            end = datetime.now().strftime("%Y%m%d")
            df = data.fetch_kline(self._code, "19900101", end)
            df = data.ensure_today_bar(df, self._code, end)
            self.done.emit(self._code, self._name, self._date, df)
        except Exception as e:  # noqa: BLE001
            self.failed.emit(self._name, str(e))


def _shot_part(text) -> str:
    """截图文件名片段：去掉 Windows 文件名不允许的字符。"""
    bad = '\\/:*?"<>|'
    out = "".join("_" if (c in bad or c.isspace()) else c for c in str(text))
    out = out.strip("._")
    return out or "未命名"


class ShotThread(QThread):
    """批量截图：后台逐只拉取日K，取到一只就交给主线程渲染保存。"""
    ready = Signal(int, str, str, str, object)   # 序号, code, name, date, df
    problem = Signal(int, str, str)              # 序号, 个股, 原因
    progress = Signal(int, int)                  # 已完成, 总数

    def __init__(self, items: list, parent=None):
        super().__init__(parent)
        self._items = list(items)
        self._stop = False

    def stop(self):
        self._stop = True

    def run(self):
        end = datetime.now().strftime("%Y%m%d")
        total = len(self._items)
        for i, (code, name, date) in enumerate(self._items):
            if self._stop:
                break
            try:
                df = data.fetch_kline(code, "19900101", end)
                df = data.ensure_today_bar(df, code, end)
            except Exception as e:  # noqa: BLE001
                self.problem.emit(i, f"{name} {code}", str(e))
                self.progress.emit(i + 1, total)
                continue
            if df is None or df.empty:
                self.problem.emit(i, f"{name} {code}", "无数据")
            else:
                self.ready.emit(i, code, name, date, df)
            self.progress.emit(i + 1, total)


class TradeDayProbe(QThread):
    """用上证指数日K判断某日是否开市（周末已在主线程判定，无需探测）。

    缓存文件名用 IDX000001，避免与平安银行 000001 的日K缓存互相覆盖。
    """
    result = Signal(str, bool)   # 日期(YYYY-MM-DD), 是否开市

    def __init__(self, date_str: str, parent=None):
        super().__init__(parent)
        self._date = date_str

    def run(self):
        try:
            day = datetime.strptime(self._date, "%Y-%m-%d")
            beg = (day - timedelta(days=20)).strftime("%Y%m%d")
            end = (day + timedelta(days=7)).strftime("%Y%m%d")
            df = data.fetch_kline("IDX000001", beg, end, secid="1.000001")
            hit = any(str(x)[:10] == self._date for x in df["date"])
            self.result.emit(self._date, hit)
        except Exception:  # noqa: BLE001
            pass


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("K线形态选股器")
        icon_path = os.path.join(
            getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))),
            "app.ico")
        if os.path.exists(icon_path):
            self.setWindowIcon(QIcon(icon_path))
        self.resize(1280, 800)
        self.settings = QSettings("StockPicker", "StockPicker")
        self._screener: ScreenerThread | None = None
        self._ds_thread: DeepSeekThread | None = None
        self._crit_dlg: "PickCriteriaDialog | None" = None
        self._min_thread: MinFetchThread | None = None
        self._day_thread: DayFetchThread | None = None
        self._day_pending = None  # 等待中的最新日K请求 (code, name, date)
        self._day_want = ""       # 当前希望显示的日K代码
        self._day_shown = None    # 已显示的日K数据标识，避免重复刷新打断缩放
        # 鼠标“按下-拖动-松开”跟踪：拖选文字/拖动平移后短暂屏蔽 Insert，
        # 防止松手瞬间的 Insert（含鼠标侧键映射）误触收藏
        self._drag_active = False
        self._drag_moved = False
        self._drag_start = None
        self._insert_block_until = 0.0
        self._overlay_cache: dict = {}   # 指数/板块日K，避免每次切股重复拉取
        self._ref_date = ""      # 离开日K模式时记住的参考日（揭示日）
        self._ref_pc = 0.0       # 参考日前一交易日收盘价
        self._trade_day_cache: dict = {}   # 日期 -> 是否开市
        self._probe: TradeDayProbe | None = None
        self._probe_want = ""    # 待探测日期（用户连续改日期时只保留最后一次）
        self._probe_cur = ""     # 正在探测的日期
        self._note_date = ""     # 当前标注对应的日期
        # AI 统计：右侧栏，样本选择 → 统计要求 → AI 整理 → 开始统计 → 结论
        self._stats_samples: list[dict] = []   # 当前样本 [{code,name,date}]
        self._stats_sample_map: dict[str, list[dict]] = {}
        self._stats_thread: StatsThread | None = None
        self._stats_prev_width = 340
        # 批量截图
        self._shot_thread: "ShotThread | None" = None
        self._shot_dlg: QProgressDialog | None = None
        self._shot_saved = 0
        self._shot_failed = 0
        self._shot_fail_msgs: list[str] = []
        self._shot_label = ""
        self._shot_cancelled = False
        # 旧版本保存过自定义K线背景的，继续视为手动颜色，不被主题覆盖
        if (self.settings.value("chart_bg")
                and self.settings.value("chart_bg_auto") is None):
            self.settings.setValue("chart_bg_auto", "0")

        splitter = QSplitter(Qt.Horizontal)
        splitter.setHandleWidth(7)      # 加宽分割条，方便鼠标拖动调整侧栏宽度
        self.setCentralWidget(splitter)
        self._splitter = splitter
        self._left_panel = self._build_left()
        splitter.addWidget(self._left_panel)
        splitter.addWidget(self._build_right())
        self._stats_panel = self._build_stats_panel()
        splitter.addWidget(self._stats_panel)
        splitter.setSizes([400, 740, 360])
        splitter.setCollapsible(0, False)
        splitter.setCollapsible(1, False)
        splitter.setCollapsible(2, False)
        self._migrate_palette()
        self._apply_ma_config()
        self.chart.set_draw_width(
            float(self.settings.value("draw_width", 1.5)))
        self._apply_text_style()
        self._apply_chart_colors()
        self._apply_rr_colors()
        self._cur_draw_code = ""   # 当前已加载标注的股票代码
        # K线界面当前显示的个股（供「收藏」按钮使用）
        self._view_stock = ("", "", "")   # (code, name, date)
        self._view_from_fav = False       # 是否来自收藏夹页签（而非筛选结果）
        self._view_spec = None            # 收藏夹记录里的选股条件
        self._view_pname = ""             # 收藏夹记录里的条件名称

        QApplication.instance().installEventFilter(self)
        self._build_appearance_menu()
        self._build_train_menu()
        geo = self.settings.value("win_geometry")
        if geo is not None:
            self.restoreGeometry(geo)
        sp = self.settings.value("splitter_state")
        if sp is not None:
            splitter.restoreState(sp)
        # restoreState 会一并恢复旧版本保存的手柄宽度，需在其后重设
        splitter.setHandleWidth(7)
        # 统计栏是新功能，默认显示；只有用户主动隐藏过统计栏才保持隐藏
        # （不沿用旧版「笔记栏」的隐藏状态，否则升级后看不到统计栏）
        stats_visible = str(self.settings.value("stats_panel_visible", "1"))
        if stats_visible == "0":
            self._set_stats_panel_visible(False)
        self._refresh_stats_sources()
        self._apply_theme()
        self.statusBar().showMessage("就绪")

    # ---------------- 外观 ----------------
    def _build_train_menu(self):
        menu = self.menuBar().addMenu("训练")
        act = menu.addAction("五分钟训练…")
        act.triggered.connect(self._open_train)

    def _open_train(self):
        """打开电脑端五分钟训练窗口（选股 → 开盘 → 买卖 → 结算）。"""
        from train_intraday import IntradayTrainDialog
        dlg = getattr(self, "_train_dlg", None)
        if dlg is None:
            dlg = IntradayTrainDialog(self, self.settings)
            self._train_dlg = dlg
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _build_appearance_menu(self):
        menu = self.menuBar().addMenu("外观")
        mt = menu.addMenu("主题")
        self._theme_acts = {}
        grp = QActionGroup(self)
        for key, theme in THEMES.items():
            act = mt.addAction(theme["label"])
            act.setCheckable(True)
            act.triggered.connect(lambda _c=False, k=key: self._set_theme(k))
            grp.addAction(act)
            self._theme_acts[key] = act
        ma = menu.addMenu("强调色")
        self._accent_acts = {}
        grp2 = QActionGroup(self)
        for label, hexv in ACCENTS:
            act = ma.addAction(label)
            act.setCheckable(True)
            act.triggered.connect(lambda _c=False, h=hexv: self._set_accent(h))
            grp2.addAction(act)
            self._accent_acts[hexv] = act
        mf = menu.addMenu("字号")
        self._font_acts = {}
        grp3 = QActionGroup(self)
        for pt in (8, 9, 10, 11, 12, 13):
            act = mf.addAction(f"{pt} 号")
            act.setCheckable(True)
            act.triggered.connect(lambda _c=False, p=pt: self._set_font_size(p))
            grp3.addAction(act)
            self._font_acts[pt] = act
        md = menu.addMenu("界面密度")
        self._density_acts = {}
        grp4 = QActionGroup(self)
        for key, d in DENSITY.items():
            act = md.addAction(d["label"])
            act.setCheckable(True)
            act.triggered.connect(lambda _c=False, k=key: self._set_density(k))
            grp4.addAction(act)
            self._density_acts[key] = act
        menu.addSeparator()
        self.act_stats_panel = menu.addAction("显示统计栏")
        self.act_stats_panel.setCheckable(True)
        self.act_stats_panel.setChecked(True)
        self.act_stats_panel.triggered.connect(self._set_stats_panel_visible)
        menu.addAction("K线配色…", self._open_color_dialog)
        menu.addAction("K线背景颜色…", self._pick_bg)
        menu.addAction("恢复默认外观", self._reset_appearance)

        mdata = self.menuBar().addMenu("数据")
        mdata.addAction("导出数据…", self._export_data)
        mdata.addAction("导入数据…", self._import_data)

        mshot = self.menuBar().addMenu("截图")
        mshot.addAction("截图当前K线", self.on_shot_current)
        mshot.addSeparator()
        mshot.addAction("批量截图：筛选结果…", self.on_shot_screener)
        mshot.addAction("批量截图：收藏夹…", self.on_shot_favorites)
        mshot.addSeparator()
        mshot.addAction("设置截图保存目录…", self.on_shot_pick_dir)
        mshot.addAction("打开截图保存目录", self.on_shot_open_dir)

        mcrit = self.menuBar().addMenu("选图标准")
        mcrit.addAction("选图标准…", self.on_pick_criteria)

        mgrade = self.menuBar().addMenu("等级评价")
        mgrade.addAction("等级标准…", self.on_grade_schemes)
        mgrade.addAction("当前收藏夹评价标准…", self.on_current_folder_grade)

        mai = self.menuBar().addMenu("AI")
        mai.addAction("AI 设置…", self.on_ai_config)

    def _sync_appearance(self):
        name = str(self.settings.value("ui_theme", DEFAULT_THEME))
        if name in self._theme_acts:
            self._theme_acts[name].setChecked(True)
        accent = str(self.settings.value("ui_accent", DEFAULT_ACCENT))
        if accent in self._accent_acts:
            self._accent_acts[accent].setChecked(True)
        try:
            pt = int(self.settings.value("ui_font_size", 9))
        except (TypeError, ValueError):
            pt = 9
        if pt in self._font_acts:
            self._font_acts[pt].setChecked(True)
        density = str(self.settings.value("ui_density", DEFAULT_DENSITY))
        if density in self._density_acts:
            self._density_acts[density].setChecked(True)

    def _apply_theme(self):
        name = str(self.settings.value("ui_theme", DEFAULT_THEME))
        theme = THEMES.get(name, THEMES[DEFAULT_THEME])
        accent = str(self.settings.value("ui_accent", DEFAULT_ACCENT))
        density = str(self.settings.value("ui_density", DEFAULT_DENSITY))
        if density not in DENSITY:
            density = DEFAULT_DENSITY
        app = QApplication.instance()
        app.setStyleSheet(build_qss(theme, accent, density,
                                    _ensure_check_png()))
        row_h = DENSITY[density]["row"]
        if hasattr(self, "table"):
            self.table.verticalHeader().setDefaultSectionSize(row_h)
        for _folder, tbl in getattr(self, "_fav_pages", []):
            tbl.verticalHeader().setDefaultSectionSize(row_h)
        for b in getattr(self, "_chart_btns", []):
            b.setFixedHeight(DENSITY[density]["ctrl_h"])
        try:
            pt = int(self.settings.value("ui_font_size", 9))
        except (TypeError, ValueError):
            pt = 9
        font = app.font()
        font.setPointSize(pt)
        app.setFont(font)
        if str(self.settings.value("chart_bg_auto", "1")) in ("1", "True", "true"):
            self.chart.set_bg(theme["chart_bg"])
            self.settings.setValue("chart_bg", theme["chart_bg"])
        else:
            self.chart.set_bg(self.settings.value("chart_bg", theme["chart_bg"]))
        # 文字默认色会随背景明暗自动切换，这里同步到工具栏色块
        if hasattr(self, "btn_font_color"):
            self._text_color_hex = self.chart.text_color()
            self._update_color_btn()
        self._sync_appearance()

    def _set_theme(self, name: str):
        self.settings.setValue("ui_theme", name)
        self._apply_theme()
        self.statusBar().showMessage(f"主题：{THEMES.get(name, {}).get('label', name)}")

    def _set_accent(self, hex_color: str):
        self.settings.setValue("ui_accent", hex_color)
        self._apply_theme()

    def _set_font_size(self, pt: int):
        self.settings.setValue("ui_font_size", pt)
        self._apply_theme()

    def _set_density(self, key: str):
        self.settings.setValue("ui_density", key)
        self._apply_theme()

    def _reset_appearance(self):
        for key in ("ui_theme", "ui_accent", "ui_font_size", "ui_density",
                    "chart_bg", "chart_bg_auto", "ma_colors", "chart_up",
                    "chart_down", "chart_draw_colors", "text_color",
                    "rr_profit_color", "rr_loss_color", "rr_entry_color",
                    "palette_v"):
            self.settings.remove(key)
        self._apply_theme()
        self._apply_ma_config()
        self._apply_text_style()
        self._apply_chart_colors()
        self._apply_rr_colors()
        self.statusBar().showMessage("已恢复默认外观与配色")

    # ---------------- UI ----------------
    def _build_left(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(8)

        grp_ai = FoldGroup("形态描述（自然语言）", self.settings, "fold_ai")
        v = QVBoxLayout(grp_ai)
        v.setContentsMargins(0, 0, 0, 0)   # 缩进交给 QSS padding，折叠盒更薄
        self.ed_desc = QPlainTextEdit()
        self.ed_desc.setPlaceholderText("例如：阳包阴 / 早晨之星 / 放量突破20日均线 …（也可 Ctrl+V 粘贴K线截图，按图生成）")
        self.ed_desc.setMaximumHeight(48)
        v.addWidget(self.ed_desc)
        self._image_b64 = ""
        self.w_img = QWidget()
        irow = QHBoxLayout(self.w_img)
        irow.setContentsMargins(0, 0, 0, 0)
        self.lb_img = QLabel()
        btn_clr_img = QPushButton("✕")
        btn_clr_img.setFixedSize(20, 20)
        btn_clr_img.setToolTip("移除截图")
        btn_clr_img.clicked.connect(self._clear_image)
        irow.addWidget(self.lb_img)
        irow.addWidget(btn_clr_img, 0, Qt.AlignTop)
        irow.addStretch(1)
        self.w_img.setVisible(False)
        v.addWidget(self.w_img)
        self.ed_interpret = QPlainTextEdit()
        self.ed_interpret.setPlaceholderText("点「① 条件梳理（AI）」后，AI 的条件理解显示在这里；可直接修改，再点「② 确认生成公式」")
        self.ed_interpret.setMaximumHeight(80)
        v.addWidget(self.ed_interpret)
        row = QHBoxLayout()
        self.btn_gen = QPushButton("① 条件梳理（AI）")
        self.btn_gen.clicked.connect(self.on_interpret)
        self.btn_confirm = QPushButton("② 确认并生成公式")
        self.btn_confirm.setEnabled(False)
        self.btn_confirm.clicked.connect(self.on_generate)
        row.addWidget(self.btn_gen)
        row.addWidget(self.btn_confirm)
        v.addLayout(row)
        grp_ai._restore = lambda: self.w_img.setVisible(bool(self._image_b64))
        grp_ai.set_folded(bool(int(self.settings.value("fold_ai", 0))))
        lay.addWidget(grp_ai)

        grp_dsl = FoldGroup("筛选条件（JSON，可手工编辑）",
                            self.settings, "fold_dsl")
        v = QVBoxLayout(grp_dsl)
        v.setContentsMargins(0, 0, 0, 0)
        prow = QHBoxLayout()
        self._patterns: dict = {}
        self.cb_patterns = QComboBox()
        self._refresh_patterns()
        self.cb_patterns.activated.connect(self._on_pattern_selected)
        btn_pat_save = QPushButton("保存条件")
        btn_pat_save.clicked.connect(self._on_pattern_save)
        btn_pat_del = QPushButton("删除")
        btn_pat_del.clicked.connect(self._on_pattern_delete)
        prow.addWidget(QLabel("已存条件"))
        prow.addWidget(self.cb_patterns, stretch=1)
        prow.addWidget(btn_pat_save)
        prow.addWidget(btn_pat_del)
        v.addLayout(prow)
        self.ed_dsl = QPlainTextEdit()
        self.ed_dsl.setFont(QFont("Consolas", 9))
        self.ed_dsl.setPlainText(json.dumps(DEFAULT_DSL, ensure_ascii=False, indent=2))
        v.addWidget(self.ed_dsl)
        lay.addWidget(grp_dsl, stretch=1)
        # 折叠时不再参与剩余空间分配，把空间让给结果列表
        grp_dsl._on_fold = lambda folded: lay.setStretch(
            lay.indexOf(grp_dsl), 0 if folded else 1)
        grp_dsl.set_folded(bool(int(self.settings.value("fold_dsl", 0))))

        grp_scan = QGroupBox("筛选范围")
        v = QVBoxLayout(grp_scan)
        v.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        self.dt_date = QDateEdit(QDate.currentDate())
        self.dt_date.setCalendarPopup(True)
        self.dt_date.setDisplayFormat("yyyy-MM-dd")
        self.dt_date.setToolTip("按 年/月/日 分段编辑，或用 ↑↓ 调整、日历选择")
        row.addWidget(QLabel("日期"))
        row.addWidget(self.dt_date)
        self.ck_range = QCheckBox("范围")
        self.ck_range.setToolTip("勾选后按起止日期区间筛选，区间内每个交易日都匹配")
        self.ck_range.toggled.connect(self._sync_date_inputs)
        self.ck_range.toggled.connect(self._on_range_toggled)
        row.addWidget(self.ck_range)
        self.lb_date_note = QLabel("")
        self.lb_date_note.setObjectName("warnnote")
        self.lb_date_note.setToolTip("所选日期为休市日时，筛选结果会为空")
        row.addWidget(self.lb_date_note)
        self.ck_today = QCheckBox("当日")
        self.ck_today.toggled.connect(self._sync_date_inputs)
        self.ck_today.toggled.connect(self._update_date_note)
        self.dt_date.dateChanged.connect(self._update_date_note)
        row.addWidget(self.ck_today)
        v.addLayout(row)

        self.w_end = QWidget()
        re = QHBoxLayout(self.w_end)
        re.setContentsMargins(0, 0, 0, 0)
        self.dt_date_end = QDateEdit(QDate.currentDate())
        self.dt_date_end.setCalendarPopup(True)
        self.dt_date_end.setDisplayFormat("yyyy-MM-dd")
        self.dt_date_end.setToolTip("区间结束日期（含当天）")
        self.dt_date_end.dateChanged.connect(self._update_date_note)
        re.addWidget(QLabel("结束"))
        re.addWidget(self.dt_date_end)
        self.w_end.setVisible(False)
        v.addWidget(self.w_end)
        self._sync_date_inputs()

        row = QHBoxLayout()
        self.cb_pool = QComboBox()
        self.cb_pool.addItems(["全部A股", "自定义代码"])
        self.ed_codes = QLineEdit()
        self.ed_codes.setPlaceholderText("600000,000001,300750 …")
        self.cb_pool.currentIndexChanged.connect(self._on_pool_changed)
        row.addWidget(QLabel("股票池"))
        row.addWidget(self.cb_pool)
        row.addWidget(self.ed_codes, stretch=1)
        v.addLayout(row)

        self.w_excl = QWidget()
        # 两行网格：单行铺开会把左栏最小宽度撑到 ~500px，导致分割条拖不动
        exgrid = QGridLayout(self.w_excl)
        exgrid.setContentsMargins(0, 0, 0, 0)
        exgrid.setSpacing(4)
        self.ck_excl = {}
        for i, (key, label, default) in enumerate((
                ("st", "剔除ST", 1), ("star", "剔除科创板", 1),
                ("chinext", "剔除创业板", 1), ("bse", "剔除北证", 1),
                ("sh", "剔除沪市", 0), ("sz", "剔除深市", 0))):
            ck = QCheckBox(label)
            ck.setChecked(bool(int(self.settings.value(f"excl_{key}", default))))
            self.ck_excl[key] = ck
            exgrid.addWidget(ck, i // 3, i % 3)
        self.w_excl.setVisible(False)
        v.addWidget(self.w_excl)
        self._on_pool_changed(0)   # 默认：全部A股

        row = QHBoxLayout()
        self.ck_force = QCheckBox("强制刷新数据")
        self.btn_scan = QPushButton("开始筛选")
        self.btn_scan.setObjectName("primary")
        self.btn_scan.clicked.connect(self.on_scan)
        row.addWidget(self.ck_force)
        row.addStretch(1)
        row.addWidget(self.btn_scan)
        v.addLayout(row)

        self.progress = QProgressBar()
        self.progress.setVisible(False)
        v.addWidget(self.progress)
        lay.addWidget(grp_scan)

        self.lb_count = QLabel("结果：0 条")
        self.lb_count.setObjectName("count")
        lay.addWidget(self.lb_count)
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["代码", "名称", "命中日期"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.ExtendedSelection)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        self.table.currentCellChanged.connect(self.on_row_changed)
        self.table.itemDoubleClicked.connect(self.on_row_double_clicked)

        self.tabs = QTabWidget()
        self.tabs.setCornerWidget(self._build_fav_corner(), Qt.TopRightCorner)
        self.tabs.tabBar().setContextMenuPolicy(Qt.CustomContextMenu)
        self.tabs.tabBar().customContextMenuRequested.connect(
            self._on_fav_tab_menu)

        w_res = QWidget()
        lr = QVBoxLayout(w_res)
        lr.setContentsMargins(0, 0, 0, 0)
        lr.addWidget(self.table)
        self.tabs.addTab(w_res, "筛选结果")

        lay.addWidget(self.tabs, stretch=2)
        self._fav_pages: list = []          # [(folder, table), ...]
        self._last_fav_folder = DEFAULT_FAV_FOLDER
        self._fav_busy = False
        self._refresh_fav_table(switch=False)
        self.tabs.setCurrentIndex(0)        # 启动默认停在「筛选结果」
        return w

    def _build_fav_corner(self) -> QWidget:
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 2, 0)
        h.setSpacing(2)
        b_add = QPushButton("+")
        b_add.setFixedSize(22, 20)
        b_add.setToolTip("新建收藏夹")
        b_add.clicked.connect(self.on_new_fav_folder)
        b_rm = QPushButton("−")
        b_rm.setFixedSize(22, 20)
        b_rm.setToolTip("删除当前收藏夹")
        b_rm.clicked.connect(self.on_delete_fav_folder)
        h.addWidget(b_add)
        h.addWidget(b_rm)
        return w

    # ---------------- AI 统计 ----------------
    def _build_stats_panel(self) -> QWidget:
        """窗口最右侧的 AI 统计栏。

        五步：① 样本选择 → ② 统计要求 → ③ AI 整理 → ④ 开始统计 → ⑤ 统计结论。
        """
        w = QWidget()
        w.setObjectName("stats_panel")
        w.setAttribute(Qt.WA_StyledBackground, True)
        w.setMinimumWidth(280)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        host = QWidget()
        v = QVBoxLayout(host)
        v.setContentsMargins(8, 8, 8, 8)
        v.setSpacing(6)

        # 标题栏
        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        lb_title = QLabel("AI 统计")
        lb_title.setObjectName("stats_title")
        btn_hide = QPushButton("×")
        btn_hide.setObjectName("stats_hide")
        btn_hide.setFixedSize(18, 18)
        btn_hide.setCursor(Qt.PointingHandCursor)
        btn_hide.setToolTip("隐藏统计栏（「外观」菜单里可重新显示）")
        btn_hide.clicked.connect(lambda: self._set_stats_panel_visible(False))
        hdr.addWidget(lb_title, stretch=1)
        hdr.addWidget(btn_hide)
        v.addLayout(hdr)

        def section(text: str) -> QLabel:
            lb = QLabel(text)
            lb.setObjectName("stats_section")
            return lb

        # ① 样本选择
        v.addWidget(section("① 样本选择"))
        row1 = QHBoxLayout()
        row1.setContentsMargins(0, 0, 0, 0)
        row1.setSpacing(4)
        row1.addWidget(QLabel("来源"))
        self.cb_stats_source = QComboBox()
        self.cb_stats_source.setMinimumWidth(140)
        self.cb_stats_source.currentIndexChanged.connect(
            self._on_stats_source_changed)
        row1.addWidget(self.cb_stats_source, stretch=1)
        self.btn_stats_refresh = QPushButton("刷新")
        self.btn_stats_refresh.setCursor(Qt.PointingHandCursor)
        self.btn_stats_refresh.setToolTip("重新读取筛选结果与收藏夹")
        self.btn_stats_refresh.clicked.connect(self._refresh_stats_sources)
        row1.addWidget(self.btn_stats_refresh)
        v.addLayout(row1)
        self.lb_stats_sample = QLabel("")
        self.lb_stats_sample.setObjectName("stats_hint")
        self.lb_stats_sample.setWordWrap(True)
        v.addWidget(self.lb_stats_sample)

        # ② 统计要求
        v.addWidget(section("② 统计要求"))
        self.ed_stats_req = QPlainTextEdit()
        self.ed_stats_req.setPlaceholderText(
            "写明要统计的要求，以及希望统计结论包含的内容。\n"
            "例如：统计命中后 5 日平均涨幅、胜率，结论给出数值和风险提示。")
        self.ed_stats_req.setFixedHeight(84)
        v.addWidget(self.ed_stats_req)

        # ③ AI 整理
        v.addWidget(section("③ AI 整理"))
        self.btn_stats_organize = QPushButton("AI 整理要求")
        self.btn_stats_organize.setCursor(Qt.PointingHandCursor)
        self.btn_stats_organize.setToolTip(
            "让 AI 把统计要求整理成清晰可执行的清单，可在此基础上修改")
        self.btn_stats_organize.clicked.connect(self.on_stats_organize)
        v.addWidget(self.btn_stats_organize)
        self.ed_stats_organized = QPlainTextEdit()
        self.ed_stats_organized.setPlaceholderText(
            "点上方按钮让 AI 整理，整理结果会显示在这里，可直接修改")
        self.ed_stats_organized.setFixedHeight(100)
        v.addWidget(self.ed_stats_organized)

        # ④ 统计
        v.addWidget(section("④ 统计"))
        self.btn_stats_run = QPushButton("开始统计")
        self.btn_stats_run.setObjectName("primary")
        self.btn_stats_run.setCursor(Qt.PointingHandCursor)
        self.btn_stats_run.setToolTip(
            "采集样本命中日前后的K线，交给 AI 完成统计并输出结论")
        self.btn_stats_run.clicked.connect(self.on_stats_run)
        v.addWidget(self.btn_stats_run)
        self.pb_stats = QProgressBar()
        self.pb_stats.setVisible(False)
        self.pb_stats.setFormat("%v/%m")
        v.addWidget(self.pb_stats)

        # ⑤ 统计结论
        v.addWidget(section("⑤ 统计结论"))
        self.ed_stats_conclusion = QPlainTextEdit()
        self.ed_stats_conclusion.setReadOnly(True)
        self.ed_stats_conclusion.setPlaceholderText("统计完成后结论显示在这里")
        v.addWidget(self.ed_stats_conclusion, stretch=1)

        v.addStretch(1)
        scroll.setWidget(host)

        outer = QVBoxLayout(w)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.addWidget(scroll)
        return w

    def _set_stats_panel_visible(self, visible: bool):
        """显示/隐藏右侧统计栏，并记住状态。"""
        if visible:
            self._stats_panel.setVisible(True)
            sizes = self._splitter.sizes()
            if len(sizes) == 3 and sizes[2] < 120:
                sizes[2] = max(self._stats_prev_width, 300)
                self._splitter.setSizes(sizes)
        else:
            sizes = self._splitter.sizes()
            if len(sizes) == 3 and sizes[2] >= 120:
                self._stats_prev_width = sizes[2]
            self._stats_panel.setVisible(False)
        self.settings.setValue("stats_panel_visible", "1" if visible else "0")
        if hasattr(self, "act_stats_panel"):
            self.act_stats_panel.setChecked(visible)

    def _collect_results_samples(self) -> list[dict]:
        out = []
        for r in range(self.table.rowCount()):
            code = self.table.item(r, 0)
            name = self.table.item(r, 1)
            date = self.table.item(r, 2)
            if code is None:
                continue
            out.append({"code": code.text(),
                        "name": name.text() if name else "",
                        "date": date.text() if date else ""})
        return out

    def _refresh_stats_sources(self):
        """重建样本来源下拉：筛选结果 + 各收藏夹。"""
        if not hasattr(self, "cb_stats_source"):
            return
        prev_key = self.cb_stats_source.currentData()
        sources = []
        res = self._collect_results_samples()
        sources.append(("results", f"筛选结果（{len(res)}）", res))
        try:
            folders, items = _read_fav_data()
        except Exception:  # noqa: BLE001
            folders, items = [DEFAULT_FAV_FOLDER], []
        for f in folders:
            fitems = [{"code": str(it.get("code", "")),
                       "name": str(it.get("name", "")),
                       "date": str(it.get("date", ""))}
                      for it in items if it.get("folder") == f]
            sources.append((f"fav:{f}", f"收藏夹：{f}（{len(fitems)}）", fitems))

        self.cb_stats_source.blockSignals(True)
        self.cb_stats_source.clear()
        self._stats_sample_map = {}
        for key, label, samples in sources:
            self.cb_stats_source.addItem(label, key)
            self._stats_sample_map[key] = samples
        # 恢复之前选中，否则选第一个非空来源
        idx = self.cb_stats_source.findData(prev_key)
        if idx < 0:
            idx = 0
            for i in range(self.cb_stats_source.count()):
                if self._stats_sample_map.get(
                        self.cb_stats_source.itemData(i)):
                    idx = i
                    break
        self.cb_stats_source.setCurrentIndex(idx)
        self.cb_stats_source.blockSignals(False)
        self._on_stats_source_changed(idx)

    def _on_stats_source_changed(self, i: int):
        if i < 0:
            return
        key = self.cb_stats_source.itemData(i)
        self._stats_samples = self._stats_sample_map.get(key, [])
        n = len(self._stats_samples)
        cap = STATS_MAX_SAMPLES
        if n > cap:
            self.lb_stats_sample.setText(
                f"已选 {n} 只样本（统计时取前 {cap} 只）")
        else:
            self.lb_stats_sample.setText(f"已选 {n} 只样本")

    def _stats_ready(self, need_req: bool):
        """返回 (conf, samples, requirement)；不满足时弹提示并返回 (None,...)。"""
        samples = self._stats_samples
        if not samples:
            QMessageBox.information(
                self, "提示",
                "请先在①选择样本来源：先「开始筛选」得到结果，或把个股加入收藏夹。")
            return None, [], ""
        conf = self._ai_conf()
        if not conf["key"]:
            QMessageBox.information(
                self, "提示", "请先在菜单「AI → AI 设置」里填写 API Key")
            return None, [], ""
        req = self.ed_stats_req.toPlainText().strip()
        org = self.ed_stats_organized.toPlainText().strip()
        if need_req and not req:
            QMessageBox.information(self, "提示", "请先在②填写统计要求")
            return None, [], ""
        if not need_req and not req and not org:
            QMessageBox.information(
                self, "提示", "请先在②填写统计要求（或先点③AI 整理）")
            return None, [], ""
        return conf, samples, (org or req)

    def _stats_set_busy(self, busy: bool):
        self.btn_stats_organize.setEnabled(not busy)
        self.btn_stats_run.setEnabled(not busy)
        self.btn_stats_run.setText("统计中…" if busy else "开始统计")

    def on_stats_organize(self):
        if self._stats_thread is not None and self._stats_thread.isRunning():
            return
        conf, samples, req = self._stats_ready(need_req=True)
        if conf is None:
            return
        self._stats_set_busy(True)
        self.ed_stats_organized.clear()
        self.ed_stats_organized.setPlaceholderText("AI 正在整理统计要求…")
        self.statusBar().showMessage("AI 正在整理统计要求…")
        self._stats_thread = StatsThread(
            conf["key"], "organize", req, samples,
            model=conf["model"], base_url=conf["base_url"], parent=self)
        self._stats_thread.done_text.connect(self._on_stats_organize_done)
        self._stats_thread.failed.connect(self._on_stats_failed)
        self._stats_thread.start()

    def _on_stats_organize_done(self, txt: str):
        self.ed_stats_organized.setPlainText(txt)
        self.ed_stats_organized.setPlaceholderText(
            "整理结果如上，可直接修改后点「开始统计」")
        self._stats_set_busy(False)
        self.statusBar().showMessage("统计要求已整理，可修改后开始统计")

    def on_stats_run(self):
        if self._stats_thread is not None and self._stats_thread.isRunning():
            return
        conf, samples, req = self._stats_ready(need_req=False)
        if conf is None:
            return
        self._stats_set_busy(True)
        self.pb_stats.setVisible(True)
        self.pb_stats.setRange(0, max(1, len(samples)))
        self.pb_stats.setValue(0)
        self.ed_stats_conclusion.clear()
        self.ed_stats_conclusion.setPlaceholderText(
            "正在采集样本K线并统计，请稍候…")
        self.statusBar().showMessage("开始统计：正在采集样本数据…")
        self._stats_thread = StatsThread(
            conf["key"], "run", self.ed_stats_req.toPlainText().strip(),
            samples,
            organized=self.ed_stats_organized.toPlainText().strip(),
            model=conf["model"], base_url=conf["base_url"], parent=self)
        self._stats_thread.progress.connect(self._on_stats_progress)
        self._stats_thread.done_text.connect(self._on_stats_run_done)
        self._stats_thread.failed.connect(self._on_stats_failed)
        self._stats_thread.start()

    def _on_stats_progress(self, done: int, total: int, name: str):
        self.pb_stats.setRange(0, max(1, total))
        self.pb_stats.setValue(done)
        self.statusBar().showMessage(
            f"统计采集中 {done}/{total}：{name}")

    def _on_stats_run_done(self, txt: str):
        self.ed_stats_conclusion.setPlainText(txt)
        self.pb_stats.setVisible(False)
        self._stats_set_busy(False)
        self.statusBar().showMessage("统计完成")

    def _on_stats_failed(self, msg: str):
        self.pb_stats.setVisible(False)
        self._stats_set_busy(False)
        self.statusBar().showMessage("统计失败")
        QMessageBox.warning(self, "统计失败", msg)

    def _on_pool_changed(self, i: int):
        all_a = self.cb_pool.itemText(i) == "全部A股"
        self.ed_codes.setVisible(not all_a)
        self.w_excl.setVisible(all_a)

    # ---------------- 休市日标注 ----------------
    def _sync_date_inputs(self, *_args):
        """日期输入联动：勾「当日」时范围失效，勾「范围」时显示结束日期。"""
        today = self.ck_today.isChecked()
        rng = self.ck_range.isChecked() and not today
        self.ck_range.setEnabled(not today)
        self.dt_date.setDisabled(today)
        self.dt_date_end.setDisabled(today)
        self.w_end.setVisible(rng)

    def _on_range_toggled(self, on: bool):
        if on and self.dt_date_end.date() < self.dt_date.date():
            self.dt_date_end.setDate(self.dt_date.date())
        self._update_date_note()

    def _update_date_note(self, *_args):
        """日期旁标注：周末本地判定，工作日尽量用上证指数日K校验。"""
        if self.ck_today.isChecked():
            self._note_date = ""
            # 盘中选“当日”时，命中基于未收盘的K线，收盘后可能变化
            self.lb_date_note.setText(
                "盘中未收盘" if data.market_is_open() else "")
            return
        if self.ck_range.isChecked():
            # 区间按交易日逐日匹配，无需休市标注
            self._note_date = ""
            self.lb_date_note.setText(
                "结束早于开始" if self.dt_date_end.date() < self.dt_date.date()
                else "")
            return
        qd = self.dt_date.date()
        text = f"{qd.year():04d}-{qd.month():02d}-{qd.day():02d}"
        day = datetime(qd.year(), qd.month(), qd.day())
        if day.weekday() >= 5:
            # 周末无需联网即可确定
            self._trade_day_cache[text] = False
            self._show_date_note(text, False, "周末")
            return
        if day.date() > datetime.now().date():
            # 未来日期无法判断是否节假日，不加标注
            self._note_date = ""
            self.lb_date_note.setText("")
            return
        known = self._trade_day_cache.get(text)
        if known is not None:
            self._show_date_note(text, known)
        else:
            self._note_date = text
            self.lb_date_note.setText("校验交易日…")
            self._request_probe(text)

    def _show_date_note(self, text: str, is_trade: bool, reason: str = "休市"):
        self._note_date = text
        if is_trade:
            self.lb_date_note.setText("")
        elif (reason == "周末"
              or text != datetime.now().strftime("%Y-%m-%d")):
            self.lb_date_note.setText(f"非交易日（{reason}）")
        else:
            # 当日盘前/盘中指数日K可能还没生成，不作休市标注
            self.lb_date_note.setText("")

    def _request_probe(self, text: str):
        """同一时间只跑一个探测线程，多余的日期只记最后一次。"""
        self._probe_want = text
        if self._probe is not None and self._probe.isRunning():
            return
        self._launch_probe()

    def _launch_probe(self):
        text, self._probe_want = self._probe_want, ""
        if not text:
            return
        self._probe_cur = text
        probe = TradeDayProbe(text, self)
        probe.result.connect(self._on_probe_result)
        probe.finished.connect(self._on_probe_done)
        self._probe = probe
        probe.start()

    def _on_probe_result(self, text: str, is_trade: bool):
        if not is_trade and text == datetime.now().strftime("%Y-%m-%d"):
            # 当日盘前/盘中指数日K可能尚未生成，不作休市判断
            return
        self._trade_day_cache[text] = is_trade
        if text == self._note_date:
            self._show_date_note(text, is_trade)

    def _on_probe_done(self):
        probe = self._probe
        if probe is None:
            return
        fail_text = self._probe_cur
        self._probe = None
        self._probe_cur = ""
        probe.deleteLater()
        if self._probe_want:
            self._launch_probe()
        elif (fail_text == self._note_date
              and fail_text not in self._trade_day_cache
              and self.lb_date_note.text() == "校验交易日…"):
            # 探测失败（断网等）时不保留占位提示
            self.lb_date_note.setText("")

    @staticmethod
    def _make_sep() -> QFrame:
        f = QFrame()
        f.setObjectName("sep")
        f.setFixedWidth(1)
        return f

    def _sync_mode_buttons(self):
        m = self.chart.mode()
        self.btn_day.setChecked(m == "day")
        self.btn_trend.setChecked(m == "trend")
        self.btn_m1.setChecked(m == "min1")
        self.btn_m5.setChecked(m == "min5")

    def _on_draw_mode_changed(self, mode: str):
        """画线工具切换（含画完自动回到选择）时同步按钮选中态。"""
        btn = self._draw_tool_map.get(mode)
        if btn is not None:
            btn.setChecked(True)

    def _on_draw_width_changed(self, value: float):
        self.chart.set_draw_width(value, apply_selected=True)
        self.settings.setValue("draw_width", float(value))

    def _build_right(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(4, 4, 4, 4)
        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.chart = KLineChart()
        self.btn_day = QPushButton("日K (Esc)")
        self.btn_trend = QPushButton("分时")
        self.btn_m1 = QPushButton("1分钟")
        self.btn_m5 = QPushButton("5分钟")
        self.btn_fit = QPushButton("全图")
        self.btn_reset = QPushButton("重置")
        self.btn_bg = QPushButton("背景")
        self.btn_sidebar = QPushButton("侧栏")
        self.btn_sidebar.setCheckable(True)
        self.btn_sidebar.setChecked(True)
        self.btn_sidebar.toggled.connect(self._left_panel.setVisible)
        self.btn_fav = QPushButton("收藏")
        self.btn_fav.setCursor(Qt.PointingHandCursor)
        self.btn_fav.setToolTip("把当前K线显示的个股加入收藏（等同 Insert 键）")
        self.btn_fav.clicked.connect(self.on_favorite_current)
        # 评级按钮组（仅在收藏夹来源时显示）
        self._grade_label = QLabel("评级")
        self._grade_label.hide()
        self._grade_buttons = {}
        self._grade_group = QButtonGroup(self)
        self._grade_group.setExclusive(True)
        for g in ("A", "B", "C", "D", "E", "F"):
            bg = QPushButton(g)
            bg.setCheckable(True)
            bg.setFixedWidth(28)
            bg.setCursor(Qt.PointingHandCursor)
            bg.setToolTip(f"评级 {g}（再次点击清除）")
            bg.hide()
            if g in GRADE_COLORS:
                bg.setStyleSheet(
                    f"QPushButton:checked {{ background: {GRADE_COLORS[g]}; color: white; border: 1px solid {GRADE_COLORS[g]}; }}"
                )
            bg.clicked.connect(lambda _c=False, gg=g: self._on_grade_click(gg))
            self._grade_buttons[g] = bg
            self._grade_group.addButton(bg)
        mode_btns = (self.btn_day, self.btn_trend, self.btn_m1, self.btn_m5)
        for b in mode_btns:
            b.setCheckable(True)
            b.setAutoExclusive(True)   # 周期按钮互斥，当前周期常亮
        self._chart_btns = [*mode_btns, self.btn_fit, self.btn_reset,
                            self.btn_bg, self.btn_sidebar, self.btn_fav]
        for b in mode_btns:
            bar.addWidget(b)
        bar.addWidget(self._make_sep())
        bar.addWidget(self.btn_reset)
        bar.addWidget(self.btn_fit)
        bar.addWidget(self._make_sep())
        bar.addWidget(self.btn_bg)
        bar.addWidget(self.btn_sidebar)
        bar.addWidget(self._make_sep())
        bar.addWidget(self.btn_fav)
        # 评级按钮（初始隐藏）
        bar.addWidget(self._make_sep())
        bar.addWidget(self._grade_label)
        for g in ("A", "B", "C", "D", "E", "F"):
            bar.addWidget(self._grade_buttons[g])
        self._grade_btns_group = (self._grade_label, *self._grade_buttons.values())
        menu = QMenu(self)
        for tname, hexv in [("深黑", "#0f1115"), ("纯黑", "#000000"),
                            ("深蓝", "#101820"), ("浅灰", "#f0f0f0")]:
            act = menu.addAction(tname)
            act.triggered.connect(
                lambda _checked=False, h=hexv: self._set_chart_bg(h))
        menu.addSeparator()
        act = menu.addAction("自选颜色…")
        act.triggered.connect(self._pick_bg)
        self.btn_bg.setMenu(menu)
        bar.addStretch(1)
        self.btn_day.clicked.connect(self.show_day)
        self.btn_trend.clicked.connect(self.show_trend)
        self.btn_m1.clicked.connect(lambda: self.show_min(1))
        self.btn_m5.clicked.connect(lambda: self.show_min(5))
        self.chart.activated.connect(self.open_min_at)
        self.btn_fit.clicked.connect(self.chart.fit_all)
        self.btn_reset.setToolTip("回到命中日：最新K线刷新为命中日K线")
        self.btn_reset.clicked.connect(self.reset_chart)
        lay.addLayout(bar)

        # 第二行工具栏：画线工具 + 均线设置 + 叠加品种
        bar2 = QHBoxLayout()
        bar2.setSpacing(6)
        self.btn_sel = QPushButton("选择")
        self.btn_line = QPushButton("直线")
        self.btn_hline = QPushButton("水平线")
        self.btn_ray = QPushButton("射线")
        self.btn_percent = QPushButton("百分位")
        self.btn_fib = QPushButton("黄金分割")
        self.btn_rr = QPushButton("盈亏比区")
        self.btn_text = QPushButton("文字")
        self.btn_clr_draw = QPushButton("清除标注")
        tool_buttons = (
            (self.btn_sel, "select"), (self.btn_line, "line"),
            (self.btn_hline, "hline"), (self.btn_ray, "ray"),
            (self.btn_percent, "percent"), (self.btn_fib, "fib"),
            (self.btn_rr, "rr"), (self.btn_text, "text"),
        )
        for b, mode in tool_buttons:
            b.setCheckable(True)
            b.setAutoExclusive(True)
            b.clicked.connect(lambda _checked=False, m=mode:
                              self.chart.set_draw_mode(m))
        self._draw_tool_map = {mode: b for b, mode in tool_buttons}
        self.chart.draw_mode_changed.connect(self._on_draw_mode_changed)
        self.btn_sel.setChecked(True)
        self.btn_rr.setToolTip("依次点击止损、止盈，再按住拖动建仓区；"
                               "选择模式下可拖动边界修改")
        self.btn_clr_draw.clicked.connect(self._on_clear_drawings)
        self._draw_btns = tuple(b for b, _mode in tool_buttons) + (
            self.btn_clr_draw,)
        for b in self._draw_btns:
            bar2.addWidget(b)
        bar2.addWidget(self._make_sep())
        bar2.addWidget(QLabel("线宽"))
        self.sp_line_w = QDoubleSpinBox()
        self.sp_line_w.setRange(0.8, 8.0)
        self.sp_line_w.setSingleStep(0.5)
        self.sp_line_w.setDecimals(1)
        self.sp_line_w.setFixedWidth(62)
        self.sp_line_w.setValue(float(self.settings.value("draw_width", 1.5)))
        self.sp_line_w.setToolTip("调整标注线宽；选中某条标注时同时修改它")
        self.sp_line_w.valueChanged.connect(self._on_draw_width_changed)
        bar2.addWidget(self.sp_line_w)
        self.btn_ma = QPushButton("均线设置")
        self.btn_ma.clicked.connect(self._open_ma_dialog)
        bar2.addWidget(self.btn_ma)
        bar2.addStretch(1)
        lay.addLayout(bar2)

        # 第三行工具栏：文字标注样式（字号/字体/颜色）
        bar3 = QHBoxLayout()
        bar3.setSpacing(6)
        bar3.addWidget(QLabel("文字样式"))
        self.cb_font = QFontComboBox()
        self.cb_font.setMaximumWidth(150)
        self.sp_font = QSpinBox()
        self.sp_font.setRange(8, 48)
        self.sp_font.setSuffix(" 号")
        self.sp_font.setMaximumWidth(72)
        self.btn_font_color = QPushButton("颜色")
        self.btn_font_color.setToolTip("修改文字标注颜色")
        self._text_color_hex = DRAW_COLORS["text"]
        self.cb_font.currentFontChanged.connect(self._on_text_style_changed)
        self.sp_font.valueChanged.connect(self._on_text_style_changed)
        self.btn_font_color.clicked.connect(self._pick_text_color)
        for ctl in (self.cb_font, self.sp_font, self.btn_font_color):
            bar3.addWidget(ctl)
        bar3.addWidget(self._make_sep())
        bar3.addWidget(QLabel("盈亏区"))
        self._rr_btns = {}
        for key, title in (("profit_color", "盈利区域颜色"),
                           ("entry_color", "建仓区域颜色"),
                           ("loss_color", "亏损区域颜色")):
            b = QPushButton()
            b.setFixedSize(26, 20)
            b.setCursor(Qt.PointingHandCursor)
            b.setToolTip(f"设置{title}；选中盈亏比区时同时修改该区")
            b.clicked.connect(
                lambda _c=False, k=key, t=title: self._pick_rr_zone_color(k, t))
            self._rr_btns[key] = b
            bar3.addWidget(b)
        bar3.addWidget(self._make_sep())
        bar3.addWidget(QLabel("叠加品种"))
        self.cb_index = QComboBox()
        self.cb_index.setMinimumWidth(150)
        self.cb_index.addItem("不叠加", ("none",))
        for code, name, secid in INDEX_LIST:
            self.cb_index.addItem(f"指数：{name}",
                                  ("index", code, name, secid))
        self.cb_index.addItem("板块：加载列表…", ("load_boards",))
        self._loading_boards = False
        self.cb_index.currentIndexChanged.connect(self._on_index_changed)
        bar3.addWidget(self.cb_index)
        self.btn_colors = QPushButton("K线配色")
        self.btn_colors.setToolTip("统一设置涨跌、均线、各类划线与盈亏比区颜色")
        self.btn_colors.clicked.connect(self._open_color_dialog)
        bar3.addWidget(self.btn_colors)
        bar3.addStretch(1)
        lay.addLayout(bar3)
        self._chart_btns.extend([*self._draw_btns, self.btn_ma,
                                 self.btn_colors])

        lay.addWidget(self.chart, stretch=1)
        hint = QLabel("滚轮/↑↓=缩放  拖动=平移  空格=下一日  Shift+空格=上一日  "
                      "鼠标/←→=十字光标  回车/双击=当日5分钟  Esc=日K  "
                      "PgUp/PgDn=切换个股  Insert 或「收藏」按钮=收藏  "
                      "Del=剔除收藏  Ctrl+Del=批量删除  "
                      "选择模式拖动标注=调整  右键标注=删除  单击文字=编辑  "
                      "画完自动回到选择")
        hint.setObjectName("hint")
        hint.setWordWrap(True)   # 自动换行；单行会把右栏最小宽度撑到 ~925px
        lay.addWidget(hint)
        return w

    # ---------------- 全局快捷键 ----------------
    def eventFilter(self, obj: QObject, ev: QEvent) -> bool:
        # 跟踪鼠标拖动：拖动（拖选文字/平移K线）刚结束时屏蔽 Insert
        et = ev.type()
        if et == QEvent.MouseButtonPress:
            self._drag_active = True
            self._drag_moved = False
            self._drag_start = ev.globalPosition().toPoint()
        elif et == QEvent.MouseMove and self._drag_active:
            if self._drag_start is not None and (
                    ev.globalPosition().toPoint() - self._drag_start
            ).manhattanLength() > 6:
                self._drag_moved = True
        elif et == QEvent.MouseButtonRelease:
            if self._drag_active and self._drag_moved:
                self._insert_block_until = time.monotonic() + 0.35
            self._drag_active = False
            self._drag_moved = False
            self._drag_start = None
        if et == QEvent.KeyPress:
            # 焦点在其它窗口（如训练窗口）时不抢全局快捷键
            if QApplication.activeWindow() is not self:
                return False
            ke: QKeyEvent = ev
            focus = QApplication.focusWidget()
            if focus is self.ed_desc and ke.matches(QKeySequence.Paste):
                md = QApplication.clipboard().mimeData()
                if md.hasImage():
                    self._attach_image(QApplication.clipboard().image())
                    return True
            editing = isinstance(focus, (QLineEdit, QPlainTextEdit,
                                         QDateEdit, QSpinBox, QComboBox))
            if ke.key() == Qt.Key_Insert:
                # 带修饰键的 Insert 属于文本框编辑快捷键（Ctrl+Insert 复制、
                # Shift+Insert 粘贴），不能抢占；文本控件内的 Insert 也忽略。
                if ke.modifiers() & (Qt.ControlModifier | Qt.ShiftModifier
                                     | Qt.AltModifier | Qt.MetaModifier):
                    return False
                if editing or self.chart.is_text_editing():
                    return False
                # 正在按住鼠标（拖动选字/拖动平移）时不响应，避免误触
                if QApplication.mouseButtons() != Qt.NoButton:
                    return False
                # 拖动进行中，或拖选/拖动刚结束（松手瞬间），同样不响应
                if self._drag_active or time.monotonic() < self._insert_block_until:
                    return False
                # 模态对话框（如均线设置）打开时不触发全局快捷键
                if QApplication.activeModalWidget() is not None:
                    return False
                # 仅在结果表格或K线图上响应，避免其它控件里误触收藏
                if focus is not self.table and focus is not self.chart:
                    return False
                rows = sorted({i.row() for i in self.table.selectedIndexes()})
                if len(rows) > 1:
                    self.on_add_favorite_batch()
                else:
                    self.on_add_favorite()
                return True
            if not editing:
                if ke.key() == Qt.Key_Space:
                    if ke.modifiers() & Qt.ShiftModifier:
                        self.chart.prev_day()
                    else:
                        before = self.chart.current_reveal_date()
                        self.chart.next_day()
                        if (self.chart.mode() == "day"
                                and self.chart.current_reveal_date() == before):
                            self.statusBar().showMessage(
                                "已显示到可揭示的最后一个交易日")
                    return True
                page = self._active_fav()
                in_table = (focus is self.table
                            or (page is not None and focus is page[1]))
                if ke.key() in (Qt.Key_Up, Qt.Key_Down) and not in_table:
                    self.chart.zoom(ke.key() == Qt.Key_Up)
                    return True
                if ke.key() in (Qt.Key_PageUp, Qt.Key_PageDown):
                    self._move_row(ke.key())
                    return True
                if ke.key() in (Qt.Key_Return, Qt.Key_Enter):
                    d = self.chart.cursor_date()
                    if d:
                        self.open_min_at(d)
                    return True
                if ke.key() == Qt.Key_Escape:
                    self.show_day()
                    return True
                if (ke.key() == Qt.Key_Delete
                        and ke.modifiers() & Qt.ControlModifier):
                    page = self._active_fav()
                    if focus is self.table:
                        return self._delete_selected_results()
                    if page is not None and focus is page[1]:
                        return self._delete_selected_favorites(page[0], page[1])
                    return False
                if ke.key() == Qt.Key_Delete and self.tabs.currentIndex() >= 1:
                    self.on_del_favorite()
                    return True
                if ke.key() in (Qt.Key_Left, Qt.Key_Right) and not in_table:
                    self.chart.cursor_move(-1 if ke.key() == Qt.Key_Left else 1)
                    return True
        return super().eventFilter(obj, ev)

    def _move_row(self, key):
        page = self._active_fav()
        t = page[1] if page else self.table
        row = t.currentRow()
        n = t.rowCount()
        if n == 0:
            return
        step = {Qt.Key_Up: -1, Qt.Key_Down: 1,
                Qt.Key_PageUp: -1, Qt.Key_PageDown: 1}[key]
        row = min(max(row + step, 0), n - 1)
        t.setCurrentCell(row, 0)

    # ---------------- 已存条件 ----------------
    def _refresh_patterns(self, select: str = ""):
        self._patterns = _load_patterns_file()
        self.cb_patterns.blockSignals(True)
        self.cb_patterns.clear()
        self.cb_patterns.addItem("（选择已存条件…）")
        self.cb_patterns.addItems(sorted(self._patterns.keys()))
        idx = self.cb_patterns.findText(select) if select else 0
        self.cb_patterns.setCurrentIndex(max(idx, 0))
        self.cb_patterns.blockSignals(False)

    def _on_pattern_selected(self, _index: int):
        name = self.cb_patterns.currentText()
        spec = self._patterns.get(name)
        if not spec:
            return
        self.ed_dsl.setPlainText(json.dumps(spec, ensure_ascii=False, indent=2))
        # 成套载入：形态描述 + AI 梳理结果 + 公式
        desc = spec.get("description", "")
        self.ed_desc.setPlainText(desc)
        interpret = spec.get("interpret", "")
        self.ed_interpret.setPlainText(interpret)
        self.btn_confirm.setEnabled(bool(interpret.strip()))
        self.statusBar().showMessage(f"已载入条件：{name}")

    def _on_pattern_save(self):
        try:
            spec = json.loads(self.ed_dsl.toPlainText())
        except json.JSONDecodeError as e:
            QMessageBox.warning(self, "条件 JSON 错误", str(e))
            return
        name, ok = QInputDialog.getText(self, "保存条件", "条件名称：",
                                        text=str(spec.get("name", "")))
        if not ok or not name.strip():
            return
        name = name.strip()
        spec["name"] = name
        # 成套保存：形态描述 + AI 梳理结果
        spec["description"] = self.ed_desc.toPlainText().strip()
        spec["interpret"] = self.ed_interpret.toPlainText().strip()
        # 关联收藏夹
        folders, _ = _read_fav_data()
        old = _load_patterns_file().get(name, {})
        default_folder = old.get("fav_folder", folders[0] if folders else DEFAULT_FAV_FOLDER)
        folder, ok2 = QInputDialog.getItem(
            self, "关联收藏夹", "收藏时自动放入：", folders,
            folders.index(default_folder) if default_folder in folders else 0,
            False)
        if not ok2:
            return
        spec["fav_folder"] = folder
        d = _load_patterns_file()
        d[name] = spec
        _save_patterns_file(d)
        self._refresh_patterns(name)
        self.statusBar().showMessage(f"条件已保存：{name}（关联收藏夹：{folder}）")

    def _on_pattern_delete(self):
        name = self.cb_patterns.currentText()
        if name not in self._patterns:
            return
        d = _load_patterns_file()
        d.pop(name, None)
        _save_patterns_file(d)
        self._refresh_patterns()
        self.statusBar().showMessage(f"条件已删除：{name}")

    # ---------------- AI ----------------
    def _ai_conf(self) -> dict:
        """读取当前 AI 配置；旧版本只存过 deepseek_key 的继续沿用。"""
        key = str(self.settings.value("ai_key", "") or "")
        if not key:
            key = str(self.settings.value("deepseek_key", "") or "")
        return {
            "provider": str(self.settings.value("ai_provider", "DeepSeek")
                            or "DeepSeek"),
            "base_url": str(self.settings.value("ai_base_url", API_URL)
                            or API_URL),
            "model": str(self.settings.value("ai_model", DEFAULT_MODEL)
                         or DEFAULT_MODEL),
            "key": key,
        }

    def on_ai_config(self):
        dlg = AiConfigDialog(self._ai_conf(), self)
        if dlg.exec() != QDialog.Accepted:
            return
        conf = dlg.result_conf()
        self.settings.setValue("ai_provider", conf["provider"])
        self.settings.setValue("ai_base_url", conf["base_url"])
        self.settings.setValue("ai_model", conf["model"])
        self.settings.setValue("ai_key", conf["key"])
        self.statusBar().showMessage(
            f"AI 设置已保存：{conf['provider']} / {conf['model']}")

    def _load_criteria_tags(self) -> dict[str, str]:
        """读取选图标准标签；兼容早期只存一条文本的配置。"""
        raw = str(self.settings.value("pick_criteria_tags", "") or "")
        if raw:
            try:
                data = json.loads(raw)
                if isinstance(data, dict):
                    return {str(k): str(v) for k, v in data.items()}
            except json.JSONDecodeError:
                pass
        old = str(self.settings.value("pick_criteria", "")).strip()
        return {"默认": old} if old else {}

    def on_pick_criteria(self):
        # 独立窗口（不挂在主界面上）：打开和操作时不会激活或带出主界面，
        # 主界面最小化时也不会跟着一起最小化。
        if self._crit_dlg is not None and self._crit_dlg.isVisible():
            self._crit_dlg.raise_()
            self._crit_dlg.activateWindow()
            return
        tags = self._load_criteria_tags()
        cur = str(self.settings.value("pick_criteria_current", "") or "")
        self._crit_dlg = PickCriteriaDialog(tags, cur)
        self._crit_dlg.setWindowModality(Qt.NonModal)
        self._crit_dlg.setAttribute(Qt.WA_DeleteOnClose, True)
        self._crit_dlg.accepted.connect(self._on_criteria_accepted)
        self._crit_dlg.destroyed.connect(self._on_criteria_destroyed)
        self._crit_dlg.show()
        self._crit_dlg.raise_()
        self._crit_dlg.activateWindow()

    def _on_criteria_destroyed(self, *_):
        self._crit_dlg = None

    def _on_criteria_accepted(self):
        if self._crit_dlg is None:
            return
        tags, cur = self._crit_dlg.result_tags()
        self.settings.setValue(
            "pick_criteria_tags", json.dumps(tags, ensure_ascii=False))
        self.settings.setValue("pick_criteria_current", cur)
        if tags:
            self.statusBar().showMessage(
                f"选图标准已保存：{len(tags)} 个标签，当前「{cur or '无'}」")
        else:
            self.statusBar().showMessage("选图标准已清空")

    # ---------------- 等级评价 ----------------
    def _collect_pnames_from_items(self) -> set:
        folders, items = _read_fav_data_with_uid()
        return {str(it.get("pattern_name") or "").strip() for it in items
                if str(it.get("pattern_name") or "").strip()}

    def on_grade_schemes(self):
        """打开等级标准管理对话框。"""
        from deepseek_client import AI_PRESETS
        grades = _read_grades()
        patterns = _load_patterns_file()
        items_pnames = self._collect_pnames_from_items()
        dlg = GradeSchemeDialog(list(AI_PRESETS.keys()), grades,
                                patterns, items_pnames, self)
        ret = dlg.exec()
        if ret != QDialog.Accepted:
            return
        new_grades = dlg.result_grades()
        schemes = dict(new_grades)
        folder_schemes = _read_folder_grades()
        # 删除标准时清理引用
        folder_schemes = {f: p for f, p in folder_schemes.items()
                          if p in schemes}
        _write_grades(schemes, folder_schemes)
        self.statusBar().showMessage(
            f"等级标准已更新：{len(schemes)} 个选股条件有标准")

    def _current_or_choose_folder(self) -> str:
        """取当前收藏夹，没选中时让用户选一个。"""
        cur = self._active_fav_folder() or self._last_fav_folder
        folders, _items = _read_fav_data_with_uid()
        if cur and cur in folders:
            return cur
        if not folders:
            return ""
        name, ok = QInputDialog.getItem(
            self, "选择收藏夹", "要为哪个收藏夹指定评价标准？",
            folders, 0, False)
        return name if ok else ""

    def on_current_folder_grade(self):
        folder = self._current_or_choose_folder()
        if not folder:
            self.statusBar().showMessage("请先新建收藏夹")
            return
        self._open_folder_grade_dialog(folder)

    def _open_folder_grade_dialog(self, folder: str):
        grades = _read_grades()
        folders, _items = _read_fav_data_with_uid()
        folder_grades = _read_folder_grades()
        cur_pat = folder_grades.get(folder, "")
        dlg = FolderGradeDialog(folder, grades, cur_pat, folders, self)
        if dlg.exec() != QDialog.Accepted:
            return
        pat = dlg.selected_pat()
        folder_grades = _read_folder_grades()
        schemes = _read_grades()
        if pat:
            if pat not in schemes:
                QMessageBox.warning(self, "评价标准",
                                    f"选股条件「{pat}」还没有等级标准，请先到「等级评价 → 等级标准」里创建")
                return
            folder_grades[folder] = pat
        else:
            folder_grades.pop(folder, None)
        _write_grades(schemes, folder_grades)
        self.statusBar().showMessage(
            f"收藏夹「{folder}」评价标准：{pat or '（不指定）'}")

    def _attach_image(self, qimg):
        if qimg.isNull():
            return
        ba = QByteArray()
        buf = QBuffer(ba)
        buf.open(QIODevice.WriteOnly)
        qimg.save(buf, "PNG")
        self._image_b64 = bytes(ba.toBase64()).decode()
        self.lb_img.setPixmap(QPixmap.fromImage(qimg).scaledToHeight(
            72, Qt.SmoothTransformation))
        self.w_img.setVisible(True)
        self.statusBar().showMessage("已附加截图，AI 将按图理解形态")

    def _clear_image(self):
        self._image_b64 = ""
        self.w_img.setVisible(False)

    def _check_desc_key(self):
        """返回 (形态描述, AI 配置)；任一缺失时返回空配置。"""
        desc = self.ed_desc.toPlainText().strip()
        if not desc and not self._image_b64:
            QMessageBox.information(self, "提示", "请先输入形态描述或粘贴K线截图")
            return "", {}
        conf = self._ai_conf()
        if not conf["key"]:
            QMessageBox.information(
                self, "提示", "请先在菜单「AI → AI 设置」里填写 API Key")
            return "", {}
        return desc, conf

    def _pick_criteria(self) -> str:
        """当前选中的选图标准标签内容；只在生成公式时使用。"""
        tags = self._load_criteria_tags()
        cur = str(self.settings.value("pick_criteria_current", "") or "")
        if cur in tags:
            return tags[cur].strip()
        return next(iter(tags.values()), "").strip()

    def on_interpret(self):
        desc, conf = self._check_desc_key()
        if not conf:
            return
        self.btn_gen.setEnabled(False)
        self.btn_gen.setText("梳理中…")
        self._ds_thread = DeepSeekThread(
            conf["key"], desc, "interpret", image_b64=self._image_b64,
            base_url=conf["base_url"], model=conf["model"], parent=self)
        self._ds_thread.done_text.connect(self._on_interpret_done)
        self._ds_thread.failed.connect(self._on_gen_failed)
        self._ds_thread.start()

    def _on_interpret_done(self, text: str):
        self.btn_gen.setEnabled(True)
        self.btn_gen.setText("① 条件梳理（AI）")
        self.ed_interpret.setPlainText(text)
        self.btn_confirm.setEnabled(True)
        self.statusBar().showMessage("条件已梳理，请检查修改后点「② 确认并生成公式」")

    def on_generate(self):
        desc, conf = self._check_desc_key()
        if not conf:
            return
        confirmed = self.ed_interpret.toPlainText().strip()
        self.btn_confirm.setEnabled(False)
        self.btn_confirm.setText("生成中…")
        self._ds_thread = DeepSeekThread(
            conf["key"], desc, "generate", confirmed,
            image_b64=self._image_b64, base_url=conf["base_url"],
            model=conf["model"], criteria=self._pick_criteria(), parent=self)
        self._ds_thread.done.connect(self._on_gen_done)
        self._ds_thread.failed.connect(self._on_gen_failed)
        self._ds_thread.start()

    def _on_gen_done(self, spec: dict):
        self.btn_confirm.setEnabled(True)
        self.btn_confirm.setText("② 确认并生成公式")
        self.ed_dsl.setPlainText(json.dumps(spec, ensure_ascii=False, indent=2))
        try:
            CompiledPattern(spec)
            self.statusBar().showMessage(f"已生成条件：{spec.get('name', '')}（可点「保存条件」收藏）")
        except PatternError as e:
            self.statusBar().showMessage("生成的条件未通过校验，自动纠错中…")
            self._start_fix(str(e))

    def _on_gen_failed(self, msg: str):
        self.btn_gen.setEnabled(True)
        self.btn_gen.setText("① 条件梳理（AI）")
        self.btn_confirm.setEnabled(bool(self.ed_interpret.toPlainText().strip()))
        self.btn_confirm.setText("② 确认并生成公式")
        QMessageBox.warning(self, "AI 调用失败", msg)

    # ---------------- 筛选 ----------------
    def _parse_pattern(self) -> CompiledPattern | None:
        try:
            spec = json.loads(self.ed_dsl.toPlainText())
            return CompiledPattern(spec)
        except json.JSONDecodeError as e:
            self._offer_fix("条件 JSON 错误", str(e))
        except PatternError as e:
            self._offer_fix("条件错误", str(e))
        return None

    # ---------------- AI 纠错 ----------------
    def _offer_fix(self, title: str, err: str):
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle(title)
        box.setText(err + "\n\n是否让 AI 自动纠错？")
        btn_fix = box.addButton("AI 纠错", QMessageBox.AcceptRole)
        box.addButton("取消", QMessageBox.RejectRole)
        box.exec()
        if box.clickedButton() is btn_fix:
            self._start_fix(err)

    def _start_fix(self, err: str):
        conf = self._ai_conf()
        if not conf["key"]:
            QMessageBox.information(
                self, "提示", "请先在菜单「AI → AI 设置」里填写 API Key")
            return
        self.btn_scan.setEnabled(False)
        self.statusBar().showMessage("AI 纠错中…")
        self._ds_thread = DeepSeekThread(
            conf["key"], self.ed_desc.toPlainText().strip(), "fix",
            bad=self.ed_dsl.toPlainText(), error=err,
            base_url=conf["base_url"], model=conf["model"], parent=self)
        self._ds_thread.done.connect(self._on_fix_done)
        self._ds_thread.failed.connect(self._on_fix_failed)
        self._ds_thread.start()

    def _on_fix_done(self, spec: dict):
        self.btn_scan.setEnabled(True)
        self.ed_dsl.setPlainText(json.dumps(spec, ensure_ascii=False, indent=2))
        try:
            CompiledPattern(spec)
            self.statusBar().showMessage("纠错完成，可重新点「开始筛选」")
        except PatternError as e:
            self.statusBar().showMessage(f"纠错后仍有问题：{e}（再点「开始筛选」可继续纠错）")

    def _on_fix_failed(self, msg: str):
        self.btn_scan.setEnabled(True)
        self.statusBar().showMessage("纠错失败")
        QMessageBox.warning(self, "AI 纠错失败", msg)

    def on_scan(self):
        if self._screener and self._screener.isRunning():
            self._screener.stop()
            self.btn_scan.setEnabled(False)
            self.statusBar().showMessage("正在停止…")
            return
        pattern = self._parse_pattern()
        if pattern is None:
            return
        if self.ck_today.isChecked():
            start = end = datetime.now().strftime("%Y-%m-%d")
        elif self.ck_range.isChecked():
            qs = self.dt_date.date()
            qe = self.dt_date_end.date()
            if qe < qs:
                QMessageBox.warning(self, "提示", "结束日期不能早于开始日期")
                return
            start = qs.toString("yyyy-MM-dd")
            end = qe.toString("yyyy-MM-dd")
        else:
            start = end = self.dt_date.date().toString("yyyy-MM-dd")

        if self.cb_pool.currentText() == "全部A股":
            excl = {}
            for key, ck in self.ck_excl.items():
                excl[key] = ck.isChecked()
                self.settings.setValue(f"excl_{key}", int(ck.isChecked()))
            pool_spec = {"mode": "all", "exclude": excl}
        else:
            codes = [c.strip() for c in self.ed_codes.text()
                     .replace("，", ",").split(",") if c.strip()]
            codes = [c for c in codes if c.isdigit() and len(c) == 6]
            if not codes:
                QMessageBox.warning(self, "提示", "请输入有效的6位股票代码")
                return
            pool_spec = {"mode": "custom", "codes": codes}

        self.table.setRowCount(0)
        self.lb_count.setText("结果：0 条")
        self.progress.setVisible(True)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.btn_scan.setText("停止")
        self._pattern = pattern
        self._scan_start = start

        self._screener = ScreenerThread(pool_spec, start, end, pattern,
                                        force_refresh=self.ck_force.isChecked(),
                                        parent=self)
        self._screener.pool_ready.connect(
            lambda n: self.progress.setRange(0, n))
        self._screener.progress.connect(self._on_progress)
        self._screener.match_found.connect(self._on_match)
        self._screener.status.connect(self.statusBar().showMessage)
        self._screener.finished_ok.connect(self._on_scan_done)
        self._screener.failed.connect(self._on_scan_failed)
        self._screener.start()

    def _on_progress(self, done: int, total: int, name: str):
        self.progress.setValue(done)
        self.statusBar().showMessage(f"筛选中 {done}/{total}：{name}")

    def _on_match(self, m: dict):
        r = self.table.rowCount()
        self.table.insertRow(r)
        for c, key in enumerate(("code", "name", "date")):
            self.table.setItem(r, c, QTableWidgetItem(m[key]))
        self.lb_count.setText(f"结果：{r + 1} 条")

    def _on_scan_done(self, count: int):
        self.btn_scan.setText("开始筛选")
        self.btn_scan.setEnabled(True)
        self.progress.setVisible(False)
        msg = f"筛选完成，共 {count} 条命中"
        msg += getattr(self._screener, "result_note", "")
        if count == 0:
            if self.ck_range.isChecked() and not self.ck_today.isChecked():
                msg += "（请确认所选日期区间内有交易日，或放宽条件）"
            else:
                msg += "（请确认所选日期是交易日，或放宽条件）"
        self.statusBar().showMessage(msg)
        if self.table.rowCount():
            self.table.setCurrentCell(0, 0)
        self._refresh_stats_sources()

    def _on_scan_failed(self, msg: str):
        self.btn_scan.setText("开始筛选")
        self.btn_scan.setEnabled(True)
        self.progress.setVisible(False)
        QMessageBox.warning(self, "筛选失败", msg)

    # ---------------- 结果联动 ----------------
    def on_row_changed(self, row: int, _col: int, _pr: int, _pc: int):
        if row < 0:
            return
        code = self.table.item(row, 0).text()
        name = self.table.item(row, 1).text()
        date = self.table.item(row, 2).text()
        self._view_from_fav = False
        self._load_day_chart(code, name, date)

    def _load_day_chart(self, code: str, name: str, date: str):
        # 保存上一只股票的标注
        if self._cur_draw_code and self._cur_draw_code != code:
            _save_drawings(self._cur_draw_code, self.chart.drawings())
        self._cur_draw_code = code
        self._view_stock = (code, name, date)
        self._day_want = code
        self._grade_buttons_sync()
        self.chart.set_drawings(_load_drawings(code))
        # 先用本地缓存秒显，网络数据在后台补齐
        cached = data.read_day_cache(code)
        if cached is not None:
            self.chart.set_data(code, name, cached, date)
            self._day_shown = self._df_key(code, cached)
            self._after_day_chart()
        else:
            self.chart.clear()
            self.chart.set_loading(f"正在加载 {name} K线…")
        self._start_day_fetch(code, name, date)

    def _start_day_fetch(self, code: str, name: str, date: str):
        if self._day_thread is not None and self._day_thread.isRunning():
            # 已有请求在跑：只记住最后一次，完成后再拉最新的
            self._day_pending = (code, name, date)
            return
        self.statusBar().showMessage(f"加载 {name} 日K数据…")
        self._day_thread = DayFetchThread(code, name, date, self)
        self._day_thread.done.connect(self._on_day_done)
        self._day_thread.failed.connect(self._on_day_failed)
        self._day_thread.start()

    def _on_day_done(self, code: str, name: str, date: str, df):
        pending = self._day_pending
        self._day_pending = None
        if code == self._day_want and self._df_key(code, df) != self._day_shown:
            self.chart.set_data(code, name, df, date)
            self._day_shown = self._df_key(code, df)
            self._after_day_chart()
        if code == self._day_want:
            self.statusBar().showMessage(f"{name} {code} 日K 命中日 {date}")
        if pending:
            self._start_day_fetch(*pending)

    def _on_day_failed(self, name: str, msg: str):
        pending = self._day_pending
        self._day_pending = None
        self.chart.set_loading("")
        self.statusBar().showMessage(f"加载 {name} 失败: {msg}")
        if pending:
            self._start_day_fetch(*pending)

    @staticmethod
    def _df_key(code: str, df):
        """日K数据指纹：代码、根数、最后日期与收盘价。"""
        if df is None or df.empty:
            return (code, 0, "", 0.0)
        return (code, len(df), str(df["date"].iloc[-1])[:10],
                float(df["close"].iloc[-1]))

    def _after_day_chart(self):
        # 指数叠加保持（若已选），重绘即可
        if self.cb_index.currentIndex() > 0:
            self._on_index_changed(self.cb_index.currentIndex())
        self._sync_mode_buttons()

    # ---------------- 收藏夹 ----------------
    def _active_fav(self):
        """当前选中的收藏夹页签 -> (folder, table)；在筛选结果页时返回 None。"""
        idx = self.tabs.currentIndex()
        if 1 <= idx <= len(self._fav_pages):
            return self._fav_pages[idx - 1]
        return None

    def _active_fav_folder(self) -> str:
        page = self._active_fav()
        return page[0] if page else ""

    def _make_fav_page(self, folder: str):
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 0, 0, 0)
        t = QTableWidget(0, 5)
        t.setHorizontalHeaderLabels(["代码", "名称", "命中日期", "选股条件", "评级"])
        t.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        # 评级列较窄、固定宽度视觉更整齐
        t.setColumnWidth(4, 46)
        t.horizontalHeader().setSectionResizeMode(4, QHeaderView.Fixed)
        t.setSelectionBehavior(QTableWidget.SelectRows)
        t.setSelectionMode(QTableWidget.ExtendedSelection)
        t.setEditTriggers(QTableWidget.NoEditTriggers)
        t.setAlternatingRowColors(True)
        t.verticalHeader().setVisible(False)
        t.currentCellChanged.connect(
            lambda r, c, pr, pc, f=folder: self._on_fav_row(f, r))
        v.addWidget(t)
        return w, t

    def _refresh_fav_table(self, switch: bool = True):
        folders, items = _read_fav_data_with_uid()
        ratings = _read_ratings()
        cur = self._active_fav_folder() or self._last_fav_folder
        stay_on_results = self.tabs.currentIndex() == 0
        self._fav_busy = True
        while self.tabs.count() > 1:
            page = self.tabs.widget(1)
            self.tabs.removeTab(1)
            page.deleteLater()
        self._fav_pages = []
        for f in folders:
            fitems = [it for it in items if it.get("folder") == f]
            page, t = self._make_fav_page(f)
            for it in fitems:
                r = t.rowCount()
                t.insertRow(r)
                vals = (it.get("code", ""), it.get("name", ""),
                        it.get("date", ""), it.get("pattern_name", ""))
                for c, v in enumerate(vals):
                    item = QTableWidgetItem(str(v))
                    if c == 3 and it.get("pattern"):
                        item.setToolTip(json.dumps(it["pattern"],
                                                   ensure_ascii=False, indent=2))
                    t.setItem(r, c, item)
                # 评级列
                grade = _grade_by_uid(str(it.get("uid", "")), ratings)
                gitem = QTableWidgetItem(grade)
                gitem.setTextAlignment(Qt.AlignCenter)
                if grade and grade in GRADE_COLORS:
                    gitem.setForeground(QColor(GRADE_COLORS[grade]))
                    font = gitem.font()
                    font.setBold(True)
                    gitem.setFont(font)
                t.setItem(r, 4, gitem)
            t.clearSelection()
            self.tabs.addTab(page, f"{f} ({len(fitems)})")
            self._fav_pages.append((f, t))
        if cur not in folders:
            cur = folders[0]
        if switch or not stay_on_results:
            for i, (f, _t) in enumerate(self._fav_pages, start=1):
                if f == cur:
                    self.tabs.setCurrentIndex(i)
                    break
        else:
            self.tabs.setCurrentIndex(0)
        self._last_fav_folder = cur
        self._fav_busy = False
        self._refresh_stats_sources()

    def on_add_favorite(self):
        row = self.table.currentRow()
        if row < 0 or self.table.item(row, 0) is None:
            self.statusBar().showMessage("请先在「筛选结果」里选中一只个股")
            return
        code = self.table.item(row, 0).text()
        name = self.table.item(row, 1).text() if self.table.item(row, 1) else ""
        date = self.table.item(row, 2).text() if self.table.item(row, 2) else ""
        spec, pname = self._current_spec_pname()
        self._favorite_add(code, name, date, spec, pname)

    def _current_spec_pname(self):
        """当前「生成公式」框里的条件与名称。"""
        spec = None
        try:
            spec = json.loads(self.ed_dsl.toPlainText())
        except json.JSONDecodeError:
            pass
        return spec, ((spec or {}).get("name") or "自定义条件")

    def on_favorite_current(self):
        """K线界面「收藏」按钮：收藏当前K线显示的个股。"""
        code, name, date = self._view_stock
        if not code:
            self.statusBar().showMessage("当前没有可收藏的个股")
            return
        if self._view_from_fav:
            spec = self._view_spec
            pname = self._view_pname or "自定义条件"
        else:
            spec, pname = self._current_spec_pname()
        self._favorite_add(code, name, date, spec, pname)

    def _current_view_uid(self) -> str:
        """找到当前 K 线视图对应的收藏条 UID（仅收藏夹来源有值）。"""
        if not self._view_from_fav:
            return ""
        code, name, date = self._view_stock
        folders, items = _read_fav_data_with_uid()
        for it in items:
            if (it.get("code") == code and it.get("date") == date
                    and str(it.get("pattern_name") or "")
                    == str(self._view_pname or "")):
                return str(it.get("uid") or "")
        return ""

    def _grade_buttons_set_visible(self, visible: bool):
        for w in self._grade_btns_group:
            w.setVisible(visible)

    def _grade_buttons_sync(self):
        """当前视图切换时同步评级按钮的显示与高亮状态。"""
        visible = self._view_from_fav and bool(self._view_stock[0])
        self._grade_buttons_set_visible(visible)
        for g, btn in self._grade_buttons.items():
            btn.blockSignals(True)
            btn.setChecked(False)
            btn.blockSignals(False)
        if visible:
            uid = self._current_view_uid()
            if uid:
                g = _grade_by_uid(uid, _read_ratings())
                if g and g in self._grade_buttons:
                    btn = self._grade_buttons[g]
                    btn.blockSignals(True)
                    btn.setChecked(True)
                    btn.blockSignals(False)

    def _on_grade_click(self, grade: str):
        """点击 A-F 评级按钮：设置；若当前已是该评级则清除。"""
        uid = self._current_view_uid()
        if not uid:
            self.statusBar().showMessage("当前个股不在收藏夹中，无法评级")
            self._grade_buttons_sync()
            return
        ratings = _read_ratings()
        cur = _grade_by_uid(uid, ratings)
        if cur == grade:
            ratings.pop(uid, None)
            action = "清除评级"
        else:
            ratings[uid] = grade
            action = f"评级 {grade}"
        _write_ratings(ratings)
        self._grade_buttons_sync()
        # 刷新收藏夹列表里的评级列
        self._refresh_fav_table(switch=False)
        self.statusBar().showMessage(f"{uid} → {action}")

    def _favorite_add(self, code: str, name: str, date: str,
                      spec, pname: str):
        """把一只个股加入收藏夹：选夹、去重、写入、刷新。"""
        folders, items = _read_fav_data()
        # 优先使用条件关联的收藏夹
        linked = self._get_linked_folder(pname)
        if linked and linked in folders:
            folder = linked
        else:
            folder = self._active_fav_folder() or self._last_fav_folder
            if folder not in folders:
                folder = folders[0]
            remembered = str(self.settings.value("fav_folder_remember", ""))
            if (self.settings.value("fav_folder_pinned") == "1"
                    and remembered in folders):
                folder = remembered
            else:
                dlg = FavFolderDialog(folders, folder,
                                      f"把 {name} {date}「{pname}」收藏到：", self)
                if dlg.exec() != QDialog.Accepted:
                    return
                folder = dlg.folder()
                if not folder:
                    return
                self.settings.setValue("fav_folder_pinned",
                                       "1" if dlg.ck_remember.isChecked() else "0")
                self.settings.setValue("fav_folder_remember", folder)
        if folder not in folders:
            folders.append(folder)
        self._last_fav_folder = folder
        for it in items:
            if (it.get("code") == code and it.get("date") == date
                    and it.get("pattern_name") == pname
                    and it.get("folder") == folder):
                self.statusBar().showMessage(
                    f"{name} {date}「{pname}」已在「{folder}」中")
                return
        items.append({"code": code, "name": name, "date": date,
                      "pattern_name": pname, "pattern": spec, "folder": folder,
                      "added": datetime.now().strftime("%Y-%m-%d %H:%M")})
        _write_fav_data(folders, items)
        self._refresh_fav_table(switch=False)
        self.statusBar().showMessage(f"已收藏到「{folder}」：{name} {date}「{pname}」")

    def _get_linked_folder(self, pattern_name: str) -> str:
        """获取条件关联的收藏夹，无关联返回空。"""
        d = _load_patterns_file()
        spec = d.get(pattern_name, {})
        return str(spec.get("fav_folder", ""))

    def on_add_favorite_batch(self):
        """把筛选结果中选中的多只个股批量收藏到同一收藏夹。"""
        rows = sorted({i.row() for i in self.table.selectedIndexes()})
        if not rows:
            cur = self.table.currentRow()
            if cur >= 0:
                rows = [cur]
        if not rows:
            self.statusBar().showMessage("请先在「筛选结果」里选中要收藏的个股")
            return
        spec = None
        try:
            spec = json.loads(self.ed_dsl.toPlainText())
        except json.JSONDecodeError:
            pass
        pname = (spec or {}).get("name") or "自定义条件"
        folders, items = _read_fav_data()
        # 优先使用条件关联的收藏夹
        linked = self._get_linked_folder(pname)
        if linked and linked in folders:
            folder = linked
        else:
            folder = self._active_fav_folder() or self._last_fav_folder
            if folder not in folders:
                folder = folders[0]
            remembered = str(self.settings.value("fav_folder_remember", ""))
            if (self.settings.value("fav_folder_pinned") == "1"
                    and remembered in folders):
                folder = remembered
            else:
                dlg = FavFolderDialog(folders, folder,
                                      f"把选中的 {len(rows)} 条结果收藏到：", self)
                if dlg.exec() != QDialog.Accepted:
                    return
                folder = dlg.folder()
                if not folder:
                    return
                self.settings.setValue("fav_folder_pinned",
                                       "1" if dlg.ck_remember.isChecked() else "0")
                self.settings.setValue("fav_folder_remember", folder)
        if folder not in folders:
            folders.append(folder)
        self._last_fav_folder = folder
        existing = {(it.get("code"), it.get("date"),
                     it.get("pattern_name"), it.get("folder")) for it in items}
        added = dup = 0
        for r in rows:
            code = self.table.item(r, 0).text() if self.table.item(r, 0) else ""
            name = self.table.item(r, 1).text() if self.table.item(r, 1) else ""
            date = self.table.item(r, 2).text() if self.table.item(r, 2) else ""
            if not code:
                continue
            key = (code, date, pname, folder)
            if key in existing:
                dup += 1
                continue
            items.append({"code": code, "name": name, "date": date,
                          "pattern_name": pname, "pattern": spec,
                          "folder": folder,
                          "added": datetime.now().strftime("%Y-%m-%d %H:%M")})
            existing.add(key)
            added += 1
        if not added:
            self.statusBar().showMessage(
                f"选中的 {len(rows)} 条均已存在于「{folder}」")
            return
        _write_fav_data(folders, items)
        self._refresh_fav_table(switch=False)
        msg = f"已批量收藏 {added} 条到「{folder}」"
        if dup:
            msg += f"（{dup} 条重复跳过）"
        self.statusBar().showMessage(msg)

    def on_del_favorite(self):
        page = self._active_fav()
        if page is None:
            self.statusBar().showMessage("请先切换到某个收藏夹页签")
            return
        folder, t = page
        row = t.currentRow()
        folders, items = _read_fav_data()
        fitems = [it for it in items if it.get("folder") == folder]
        if row < 0 or row >= len(fitems):
            self.statusBar().showMessage("请先在当前收藏夹里选中一条")
            return
        it = fitems[row]
        items = [x for x in items
                 if not (x.get("code") == it.get("code")
                         and x.get("date") == it.get("date")
                         and x.get("pattern_name") == it.get("pattern_name")
                         and x.get("folder") == folder)]
        _write_fav_data(folders, items)
        self._refresh_fav_table()
        self.statusBar().showMessage(
            f"已从「{folder}」移除 {it.get('name', '')} {it.get('date', '')}")

    @staticmethod
    def _selected_rows(table) -> list[int]:
        """表格中选中的行号；没有选区时退回当前行。"""
        rows = sorted({i.row() for i in table.selectedIndexes()})
        if rows:
            return rows
        row = table.currentRow()
        return [row] if row >= 0 else []

    def _delete_selected_results(self) -> bool:
        """批量删除筛选结果中选中的个股。"""
        rows = self._selected_rows(self.table)
        if not rows:
            self.statusBar().showMessage("请先在筛选结果里选中要删除的个股")
            return True
        n = len(rows)
        ok = QMessageBox.question(
            self, "批量删除筛选结果", f"删除选中的 {n} 条筛选结果？")
        if ok != QMessageBox.Yes:
            return True
        for r in sorted(rows, reverse=True):
            self.table.removeRow(r)
        self.lb_count.setText(f"结果：{self.table.rowCount()} 条")
        self.statusBar().showMessage(f"已删除 {n} 条筛选结果")
        return True

    def _delete_selected_favorites(self, folder: str, table) -> bool:
        """批量删除当前收藏夹中选中的收藏。"""
        rows = self._selected_rows(table)
        if not rows:
            self.statusBar().showMessage("请先选中要删除的收藏")
            return True
        folders, items = _read_fav_data()
        fitems = [it for it in items if it.get("folder") == folder]
        keys = set()
        for r in rows:
            if 0 <= r < len(fitems):
                it = fitems[r]
                keys.add((it.get("code"), it.get("date"),
                          it.get("pattern_name")))
        if not keys:
            return True
        n = len(keys)
        ok = QMessageBox.question(
            self, "批量删除收藏", f"从「{folder}」删除选中的 {n} 条收藏？")
        if ok != QMessageBox.Yes:
            return True
        kept = [it for it in items
                if not (it.get("folder") == folder
                        and (it.get("code"), it.get("date"),
                             it.get("pattern_name")) in keys)]
        _write_fav_data(folders, kept)
        self._refresh_fav_table()
        self.statusBar().showMessage(f"已从「{folder}」删除 {n} 条收藏")
        return True

    # ---------------- 收藏夹管理 ----------------
    def on_new_fav_folder(self):
        name, ok = QInputDialog.getText(self, "新建收藏夹", "收藏夹名称：")
        name = (name or "").strip()
        if not ok or not name:
            return
        folders, items = _read_fav_data()
        if name in folders:
            self.statusBar().showMessage(f"收藏夹「{name}」已存在")
            return
        folders.append(name)
        _write_fav_data(folders, items)
        self._last_fav_folder = name
        self._refresh_fav_table()
        self._select_fav_folder(name)
        self.statusBar().showMessage(f"已新建收藏夹「{name}」")

    def on_rename_fav_folder(self):
        old = self._active_fav_folder() or self._last_fav_folder
        if not old:
            self.statusBar().showMessage("请在收藏夹页签上右键重命名")
            return
        name, ok = QInputDialog.getText(self, "重命名收藏夹", "新名称：",
                                        text=old)
        name = (name or "").strip()
        if not ok or not name or name == old:
            return
        folders, items = _read_fav_data()
        if name in folders:
            self.statusBar().showMessage(f"收藏夹「{name}」已存在")
            return
        if old in folders:
            folders[folders.index(old)] = name
        for it in items:
            if it.get("folder") == old:
                it["folder"] = name
        # 同步 folder_schemes 里的绑定
        schemes = _read_grades()
        folder_grades = _read_folder_grades()
        if old in folder_grades:
            folder_grades[name] = folder_grades.pop(old)
            _write_grades(schemes, folder_grades)
        _write_fav_data(folders, items)
        self._last_fav_folder = name
        self._refresh_fav_table()
        self._select_fav_folder(name)
        self.statusBar().showMessage(f"已重命名「{old}」→「{name}」")

    def on_delete_fav_folder(self):
        old = self._active_fav_folder()
        folders, items = _read_fav_data()
        if not old:
            self.statusBar().showMessage("请先切换到要删除的收藏夹页签")
            return
        if len(folders) <= 1:
            self.statusBar().showMessage("至少保留一个收藏夹")
            return
        n = sum(1 for it in items if it.get("folder") == old)
        ret = QMessageBox.question(
            self, "删除收藏夹",
            f"删除收藏夹「{old}」及其中 {n} 条收藏？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if ret != QMessageBox.Yes:
            return
        folders = [f for f in folders if f != old]
        items = [it for it in items if it.get("folder") != old]
        # 清理 folder_schemes 里的绑定
        schemes = _read_grades()
        folder_grades = _read_folder_grades()
        if old in folder_grades:
            folder_grades.pop(old, None)
            _write_grades(schemes, folder_grades)
        _write_fav_data(folders, items)
        self._last_fav_folder = folders[0]
        self._refresh_fav_table()
        self.statusBar().showMessage(f"已删除收藏夹「{old}」")

    def _select_fav_folder(self, name: str):
        for i, (f, _t) in enumerate(self._fav_pages, start=1):
            if f == name:
                self.tabs.setCurrentIndex(i)
                self._last_fav_folder = name
                return

    def _on_fav_tab_menu(self, pos):
        idx = self.tabs.tabBar().tabAt(pos)
        if idx <= 0:
            return
        self.tabs.setCurrentIndex(idx)
        folder = self.tabs.tabText(idx).split(" (")[0]
        menu = QMenu(self)
        menu.addAction("重命名收藏夹", self.on_rename_fav_folder)
        menu.addAction("删除收藏夹", self.on_delete_fav_folder)
        menu.addSeparator()
        menu.addAction("指定评价标准…",
                       lambda: self._open_folder_grade_dialog(folder))
        menu.exec(self.tabs.tabBar().mapToGlobal(pos))

    def on_load_fav_pattern(self):
        page = self._active_fav()
        if page is None:
            self.statusBar().showMessage("请先切换到某个收藏夹页签")
            return
        folder, t = page
        row = t.currentRow()
        folders, items = _read_fav_data()
        fitems = [it for it in items if it.get("folder") == folder]
        if row < 0 or row >= len(fitems):
            self.statusBar().showMessage("请先在当前收藏夹里选中一条")
            return
        spec = fitems[row].get("pattern")
        if not spec:
            self.statusBar().showMessage("该收藏没有保存条件")
            return
        self.ed_dsl.setPlainText(json.dumps(spec, ensure_ascii=False, indent=2))
        self.statusBar().showMessage(
            f"已载入条件「{spec.get('name', '')}」，可直接点「开始筛选」")

    def _on_fav_row(self, folder: str, row: int):
        if self._fav_busy or row < 0:
            return
        folders, items = _read_fav_data()
        fitems = [it for it in items if it.get("folder") == folder]
        if row >= len(fitems):
            return
        it = fitems[row]
        self._last_fav_folder = folder
        self._view_from_fav = True
        self._view_spec = it.get("pattern")
        self._view_pname = str(it.get("pattern_name", "") or "")
        self._load_day_chart(it.get("code", ""), it.get("name", ""),
                             it.get("date", ""))
        self.statusBar().showMessage(
            f"{it.get('name', '')} {it.get('code', '')}  "
            f"命中日 {it.get('date', '')}  条件「{it.get('pattern_name', '')}」"
            f"  〔{folder}〕")

    def on_row_double_clicked(self, _item):
        self.chart.setFocus()

    # ---------------- 图表模式切换 ----------------
    def _set_chart_bg(self, hex_color: str):
        self.chart.set_bg(hex_color)
        self.settings.setValue("chart_bg", hex_color)
        self.settings.setValue("chart_bg_auto", "0")   # 手动选色后不再随主题
        self._sync_appearance()

    def _pick_bg(self):
        c = QColorDialog.getColor(
            QColor(self.settings.value("chart_bg", "#0f1115")),
            self, "选择K线背景色")
        if c.isValid():
            self._set_chart_bg(c.name())

    def _ref_info(self):
        """参考日（揭示日）与昨收。日K模式下实时取自图表并记住。"""
        if self.chart.mode() == "day":
            d = self.chart.current_reveal_date()
            if d:
                self._ref_date = d
                self._ref_pc = self.chart.prev_close_of_reveal()
        return self._ref_date, self._ref_pc

    def _current_code_name(self):
        page = self._active_fav()
        if page is not None:
            t = page[1]
            row = t.currentRow()
            if 0 <= row < t.rowCount():
                c0, c1 = t.item(row, 0), t.item(row, 1)
                if c0:
                    return c0.text(), (c1.text() if c1 else "")
        row = self.table.currentRow()
        if row < 0:
            return "", ""
        return self.table.item(row, 0).text(), self.table.item(row, 1).text()

    def show_day(self):
        if self.chart.mode() == "day":
            return
        code, name = self._current_code_name()
        if not code:
            return
        md = self.chart.match_date() or self._ref_date
        self._load_day_chart(code, name, md)

    def reset_chart(self):
        """重置：最新K线回到命中日后 5 个交易日（分钟/分时同样适用）。"""
        code, name = self._current_code_name()
        if not code:
            return
        md = self.chart.match_date()
        if self.chart.mode() != "day" and md:
            self._load_day_chart(code, name, md)
        self.chart.reset_to_match()
        self._ref_date = self.chart.current_reveal_date()
        self._ref_pc = self.chart.prev_close_of_reveal()
        if self._ref_date:
            self.statusBar().showMessage(f"已重置到命中日后 5 个交易日 {self._ref_date}")
        self._sync_mode_buttons()

    # ---------------- 画线 / 均线 / 指数叠加 ----------------
    def _on_clear_drawings(self):
        self.chart.clear_drawings()
        code = self._current_code_name()[0]
        if code:
            _save_drawings(code, [])
        self.statusBar().showMessage("已清除当前个股的全部标注")

    def _migrate_palette(self):
        """旧版默认色偏荧光，升级后一次性清掉旧配色存储，套用柔和新配色。"""
        if str(self.settings.value("palette_v", "")) == PALETTE_VERSION:
            return
        for key in ("ma_colors", "chart_up", "chart_down",
                    "chart_draw_colors", "rr_profit_color",
                    "rr_loss_color", "rr_entry_color", "text_color"):
            self.settings.remove(key)
        self.settings.setValue("palette_v", PALETTE_VERSION)

    def _apply_chart_colors(self):
        saved_up = self.settings.value("chart_up")
        saved_down = self.settings.value("chart_down")
        if saved_up and saved_down:
            self.chart.set_updown_colors(str(saved_up), str(saved_down))
        try:
            saved = json.loads(
                self.settings.value("chart_draw_colors", "{}") or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            saved = {}
        if isinstance(saved, dict):
            self.chart.set_draw_colors(saved)

    def _open_color_dialog(self):
        """统一的K线配色设置：涨跌、均线、划线、盈亏比区。"""
        periods, ma_colors = self.chart.ma_config()
        up, down = self.chart.updown_colors()
        dlg = ColorSchemeDialog(up, down, list(zip(periods, ma_colors)),
                                self.chart.draw_colors(),
                                self.chart.rr_colors(), self)
        if dlg.exec() != QDialog.Accepted:
            return
        res = dlg.result_colors()
        apply_sel = dlg.apply_selected()
        self.chart.set_updown_colors(res["up"], res["down"])
        self.chart.set_draw_colors(res, apply_selected=apply_sel)
        new_colors = [res[f"ma:{p}"] for p in periods]
        self.chart.set_ma_config(periods, new_colors)
        self.chart.set_rr_colors(res["profit_color"], res["loss_color"],
                                 res["entry_color"], apply_selected=apply_sel)
        # 文字标注颜色与工具栏色块保持一致
        self._text_color_hex = res["text"]
        self._update_color_btn()
        self.chart.set_text_style(self.cb_font.currentFont().family(),
                                  self.sp_font.value(), res["text"])
        # 持久化
        self.settings.setValue("chart_up", res["up"])
        self.settings.setValue("chart_down", res["down"])
        self.settings.setValue("chart_draw_colors", json.dumps(
            {k: res[k] for k in ("line", "hline", "ray", "percent",
                                 "fib", "rr", "text")},
            ensure_ascii=False))
        self.settings.setValue("ma_colors", json.dumps(new_colors))
        self.settings.setValue("text_color", res["text"])
        for key in ("profit_color", "loss_color", "entry_color"):
            self.settings.setValue(f"rr_{key}", res[key])
        self._update_rr_buttons()
        self.statusBar().showMessage("K线配色已更新")

    def _open_ma_dialog(self):
        periods, colors = self.chart.ma_config()
        dlg = MaConfigDialog(periods, colors, self.chart.ma_width(), self)
        if dlg.exec() == QDialog.Accepted:
            periods, colors = dlg.result_config()
            width = dlg.result_width()
            if periods:
                self.chart.set_ma_config(periods, colors, width)
                self.settings.setValue("ma_periods",
                                       json.dumps(periods))
                self.settings.setValue("ma_colors",
                                       json.dumps(colors))
                self.settings.setValue("ma_width", width)
                self.statusBar().showMessage(
                    f"均线已更新：{','.join(str(p) for p in periods)}")

    def _apply_ma_config(self):
        try:
            periods = json.loads(self.settings.value("ma_periods", "[]"))
            colors = json.loads(self.settings.value("ma_colors", "[]"))
            width = float(self.settings.value("ma_width", 1.2))
        except (TypeError, ValueError, json.JSONDecodeError):
            periods, colors, width = [], [], 1.2
        if not periods:
            periods, colors = [5, 10, 20, 30], None
        self.chart.set_ma_config(periods, colors or None, width)

    def _on_index_changed(self, idx: int):
        if idx <= 0 or self._loading_boards:
            if idx == 0:
                self.chart.clear_overlay()
            return
        spec = self.cb_index.itemData(idx)
        if not spec:
            return
        if spec[0] == "none":
            self.chart.clear_overlay()
            return
        if spec[0] == "load_boards":
            self._load_boards(idx)
            return
        kind, code, name, secid = spec
        df = self._overlay_cache.get(secid)
        if df is None:
            self.statusBar().showMessage(f"加载 {name} 日K数据中…")
            try:
                beg = "19900101"
                end = datetime.now().strftime("%Y%m%d")
                df = data.fetch_kline(code, beg, end, secid=secid)
            except Exception as e:  # noqa: BLE001
                self.statusBar().showMessage(f"{name} 加载失败：{e}")
                self.chart.clear_overlay()
                return
            if df is None or df.empty:
                self.statusBar().showMessage(f"{name} 数据加载失败")
                self.chart.clear_overlay()
                return
            self._overlay_cache[secid] = df
        self.chart.set_overlay(code, name, df, kind)
        self.statusBar().showMessage(f"已叠加 {name} 日K（橙/蓝蜡烛）")

    def _load_boards(self, idx: int):
        """加载东财行业板块列表并填充下拉，随后叠加第一个板块。"""
        self.statusBar().showMessage("加载板块列表中…")
        boards = data.fetch_board_list()
        if not boards:
            self.statusBar().showMessage("板块列表加载失败，请检查网络后重试")
            self._loading_boards = True
            self.cb_index.setCurrentIndex(0)
            self._loading_boards = False
            return
        self._loading_boards = True
        self.cb_index.removeItem(idx)
        for code, name in boards:
            self.cb_index.addItem(f"板块：{name}",
                                  ("board", code, name, f"90.{code}"))
        self._loading_boards = False
        self.cb_index.setCurrentIndex(min(idx, self.cb_index.count() - 1))
        self.statusBar().showMessage(f"已加载 {len(boards)} 个行业板块")

    # ---------------- 文字标注样式 ----------------
    def _on_text_style_changed(self, *_args):
        self.chart.set_text_style(self.cb_font.currentFont().family(),
                                  self.sp_font.value(),
                                  self._text_color_hex)
        self.settings.setValue("text_font_family",
                               self.cb_font.currentFont().family())
        self.settings.setValue("text_font_size", self.sp_font.value())
        self.settings.setValue("text_color", self._text_color_hex)

    def _pick_text_color(self):
        c = QColorDialog.getColor(QColor(self._text_color_hex), self,
                                  "文字颜色")
        if c.isValid():
            self._text_color_hex = c.name()
            self._update_color_btn()
            self._on_text_style_changed()

    def _update_color_btn(self):
        self.btn_font_color.setStyleSheet(
            f"background:{self._text_color_hex};color:"
            f"{'#000' if QColor(self._text_color_hex).lightness() > 150 else '#fff'};")

    def _apply_text_style(self):
        fam = str(self.settings.value("text_font_family", ""))
        size = int(self.settings.value("text_font_size", 12))
        color = str(self.settings.value("text_color", DRAW_COLORS["text"]))
        self._text_color_hex = color
        if fam:
            self.cb_font.setCurrentFont(QFont(fam))
        self.sp_font.setValue(max(8, min(48, size)))
        self._update_color_btn()
        self.chart.set_text_style(self.cb_font.currentFont().family(),
                                  self.sp_font.value(), color)

    def _pick_rr_zone_color(self, key: str, title: str):
        """单独设置某一个盈亏比区的颜色。"""
        current = self.chart.rr_colors()
        color = QColorDialog.getColor(QColor(current[key]), self, f"设置{title}")
        if not color.isValid():
            return
        values = dict(current)
        values[key] = color.name()
        self.chart.set_rr_colors(values["profit_color"], values["loss_color"],
                                 values["entry_color"], apply_selected=True)
        self.settings.setValue(f"rr_{key}", color.name())
        self._update_rr_buttons()
        self.statusBar().showMessage(f"{title}已更新")

    def _update_rr_buttons(self):
        colors = self.chart.rr_colors()
        for key, btn in getattr(self, "_rr_btns", {}).items():
            btn.setStyleSheet(
                f"background:{colors.get(key, '#888888')};"
                "border:1px solid #6b7280;border-radius:4px;")

    def _apply_rr_colors(self):
        current = self.chart.rr_colors()
        values = {key: str(self.settings.value(f"rr_{key}", default))
                  for key, default in current.items()}
        self.chart.set_rr_colors(values["profit_color"], values["loss_color"],
                                 values["entry_color"])
        self._update_rr_buttons()

    def show_trend(self):
        ref, pc = self._ref_info()
        code, name = self._current_code_name()
        if not ref or not code:
            return
        self._start_min_fetch("trend", code, name,
                              f"{ref} 09:00:00", f"{ref} 15:30:00",
                              date_str=ref, prev_close=pc)

    def show_min(self, klt: int):
        # 以当前K线（十字光标）为准；无光标则用揭示日
        ref = self.chart.cursor_date() or self._ref_info()[0]
        self._open_min(klt, ref)

    def open_min_at(self, date: str):
        """双击K线 / 回车：打开该日的5分钟图。"""
        if not date:
            return
        self._ref_date = date
        self._open_min(5, date)

    def _open_min(self, klt: int, ref: str):
        code, name = self._current_code_name()
        if not code:
            return
        # 命中日前后各 60 天：前 60 天靠新浪回退源补，后 60 天东财就能覆盖
        end = datetime.now()
        beg = end - timedelta(days=14 if klt == 1 else 120)
        if ref:
            try:
                ref_dt = datetime.strptime(ref, "%Y-%m-%d")
            except ValueError:
                ref_dt = end
            # 确保命中日前后各 60 天都在区间里
            beg = min(beg, ref_dt - timedelta(days=60))
            end = max(end, ref_dt + timedelta(days=3))
        self._start_min_fetch(f"min{klt}", code, name,
                              beg.strftime("%Y-%m-%d 09:00:00"),
                              end.strftime("%Y-%m-%d 15:30:00"),
                              date_str=ref)

    def _start_min_fetch(self, mode: str, code: str, name: str,
                         beg: str, end: str,
                         date_str: str = "", prev_close: float = 0.0):
        if self._min_thread and self._min_thread.isRunning():
            return
        # 切到分钟/分时后，迟到的日K结果不再覆盖当前图
        self._day_want = ""
        for b in (self.btn_trend, self.btn_m1, self.btn_m5):
            b.setEnabled(False)
        self.statusBar().showMessage(f"加载 {name} 分钟数据…")
        self._min_thread = MinFetchThread(code, mode, beg, end,
                                          date_str, prev_close, self)
        self._min_thread.done.connect(self._on_min_done)
        self._min_thread.failed.connect(self._on_min_failed)
        self._min_thread.start()

    def _on_min_done(self, mode: str, df, code: str,
                     date_str: str, prev_close: float):
        for b in (self.btn_trend, self.btn_m1, self.btn_m5):
            b.setEnabled(True)
        name_item = self.table.item(self.table.currentRow(), 1)
        name = name_item.text() if name_item else ""
        if mode == "trend":
            self.chart.set_trend_data(code, name, df, prev_close, date_str)
            self.statusBar().showMessage(f"{name} {date_str} 分时")
        else:
            klt = 5 if mode == "min5" else 1
            self.chart.set_min_data(code, name, klt, df, anchor_date=date_str)
            if date_str and self.chart.anchor_index() < 0:
                self.statusBar().showMessage(
                    f"{name} {klt}分钟：接口仅提供近期数据，{date_str} 无分钟数据；"
                    f"已显示最近区间")
            else:
                self.statusBar().showMessage(
                    f"{name} {klt}分钟：右缘已对齐 {date_str or '最新'}，"
                    f"滚轮缩放查看跨日历史，Esc 返回日K")
        self._sync_mode_buttons()

    def _on_min_failed(self, msg: str):
        for b in (self.btn_trend, self.btn_m1, self.btn_m5):
            b.setEnabled(True)
        self.statusBar().showMessage(f"分钟数据加载失败：{msg}")

    # ---------------- 数据导出 / 导入 ----------------
    def _export_data(self):
        path, _ = QFileDialog.getSaveFileName(
            self, "导出数据", "klinepicker_backup.json", "JSON 文件 (*.json)")
        if not path:
            return
        try:
            data = {
                "version": 1,
                "export_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "favorites": dict(zip(("folders", "items"),
                                      _read_fav_data_with_uid())),
                "patterns": _load_patterns_file(),
                "ratings": _read_ratings(),
                "grades": _read_grades_raw(),
                "drawings": {},
            }
            # 导出所有画线标注
            ddir = _drawings_dir()
            if os.path.isdir(ddir):
                for fn in os.listdir(ddir):
                    if fn.endswith(".json"):
                        code = fn[:-5]
                        data["drawings"][code] = _load_drawings(code)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            self.statusBar().showMessage(f"数据已导出：{path}")
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, "导出失败", str(e))

    def _import_data(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "导入数据", "", "JSON 文件 (*.json)")
        if not path:
            return
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("文件格式不正确")
            # 导入收藏夹
            fav = data.get("favorites")
            if fav and isinstance(fav, dict):
                folders = fav.get("folders", [DEFAULT_FAV_FOLDER])
                items = fav.get("items", [])
                _write_fav_data(folders, items)
                self._refresh_fav_table()
            # 导入条件
            pats = data.get("patterns")
            if pats and isinstance(pats, dict):
                d = _load_patterns_file()
                d.update(pats)
                _save_patterns_file(d)
                self._refresh_patterns()
            # 导入评级
            ratings = data.get("ratings")
            if ratings and isinstance(ratings, dict):
                _write_ratings({str(k): str(v) for k, v in ratings.items()
                                if str(v) in ("A", "B", "C", "D", "E", "F")})
                self._refresh_fav_table(switch=False)
                self._grade_buttons_sync()
            # 导入等级标准（含收藏夹绑定）
            grades_raw = data.get("grades")
            if grades_raw and isinstance(grades_raw, dict):
                schemes = (grades_raw.get("schemes")
                           if isinstance(grades_raw.get("schemes"), dict) else {})
                folder_schemes = (grades_raw.get("folder_schemes")
                                  if isinstance(grades_raw.get("folder_schemes"),
                                                dict) else {})
                _write_grades(schemes, folder_schemes)
            # 导入画线标注
            drawings = data.get("drawings")
            if drawings and isinstance(drawings, dict):
                for code, items in drawings.items():
                    _save_drawings(code, items)
                # 刷新当前股票的标注
                cur = self._current_code_name()[0]
                if cur:
                    self.chart.set_drawings(_load_drawings(cur))
            self.statusBar().showMessage("数据导入完成")
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, "导入失败", str(e))

    # ---------------- 截图 ----------------
    def _shot_dir(self) -> str:
        """截图保存目录：用户设置优先，否则放到系统图片目录。"""
        path = str(self.settings.value("shot_dir", "") or "").strip()
        if not path:
            base = QStandardPaths.writableLocation(
                QStandardPaths.PicturesLocation) or os.path.expanduser("~")
            path = os.path.join(base, "KLine选股截图")
        try:
            os.makedirs(path, exist_ok=True)
        except OSError:
            pass
        return path

    def on_shot_pick_dir(self):
        cur = self._shot_dir()
        path = QFileDialog.getExistingDirectory(self, "选择截图保存目录", cur)
        if path:
            self.settings.setValue("shot_dir", path)
            self.statusBar().showMessage(f"截图保存目录：{path}")

    def on_shot_open_dir(self):
        QDesktopServices.openUrl(QUrl.fromLocalFile(self._shot_dir()))

    def on_shot_current(self):
        code, name, date = self._view_stock
        if not code or not self.chart.has_data():
            self.statusBar().showMessage("当前没有可截图的K线")
            return
        now = datetime.now().strftime("%H%M%S")
        fname = (f"{_shot_part(code)}_{_shot_part(name)}_"
                 f"{_shot_part(date)}_{now}.png")
        path = os.path.join(self._shot_dir(), fname)
        # 日K用离屏渲染，统一截到命中日后 5 个交易日；分钟/分时保持所见即所得
        df = self.chart.dataframe() if self.chart.mode() == "day" else None
        if df is not None and not df.empty:
            pm = self._chart_shot_pixmap(code, name, date, df)
        else:
            pm = self.chart.grab()
        if pm.save(path, "PNG"):
            self.statusBar().showMessage(f"已保存截图：{path}")
        else:
            QMessageBox.warning(self, "截图失败", f"无法保存到：{path}")

    def on_shot_screener(self):
        items = []
        for r in range(self.table.rowCount()):
            it0 = self.table.item(r, 0)
            if it0 is None or not it0.text():
                continue
            nm = self.table.item(r, 1)
            dt = self.table.item(r, 2)
            items.append((it0.text(), nm.text() if nm else "",
                          dt.text() if dt else ""))
        if not items:
            QMessageBox.information(self, "批量截图", "筛选结果为空，请先执行筛选")
            return
        self._start_shot_batch(items, "筛选结果")

    def on_shot_favorites(self):
        folders, items = _read_fav_data()
        if not items:
            QMessageBox.information(self, "批量截图", "收藏夹为空")
            return
        opts = ["全部收藏夹"] + list(folders)
        cur = self._active_fav_folder()
        idx = opts.index(cur) if cur in opts else 0
        sel, ok = QInputDialog.getItem(self, "批量截图", "选择要截图的收藏夹：",
                                       opts, idx, False)
        if not ok or not sel:
            return
        seen = set()
        picked = []
        for it in items:
            if sel != "全部收藏夹" and it.get("folder") != sel:
                continue
            code = str(it.get("code", ""))
            date = str(it.get("date", ""))
            if not code or (code, date) in seen:
                continue
            seen.add((code, date))
            picked.append((code, str(it.get("name", "")), date))
        if not picked:
            QMessageBox.information(self, "批量截图", "所选收藏夹没有可截图的个股")
            return
        self._start_shot_batch(picked, sel)

    def _start_shot_batch(self, items: list, label: str):
        if self._shot_thread is not None and self._shot_thread.isRunning():
            self.statusBar().showMessage("正在批量截图，请稍候")
            return
        if not items:
            return
        self._shot_saved = 0
        self._shot_failed = 0
        self._shot_fail_msgs = []
        self._shot_label = label
        self._shot_cancelled = False
        dlg = QProgressDialog("准备批量截图…", "取消", 0, len(items), self)
        dlg.setWindowTitle("批量截图")
        dlg.setWindowModality(Qt.WindowModal)
        dlg.setMinimumDuration(0)
        dlg.setAutoClose(False)
        dlg.setAutoReset(False)
        self._shot_dlg = dlg
        th = ShotThread(items, self)
        self._shot_thread = th
        th.ready.connect(self._on_shot_ready)
        th.problem.connect(self._on_shot_problem)
        th.progress.connect(self._on_shot_progress)
        th.finished.connect(self._on_shot_finished)
        dlg.canceled.connect(self._on_shot_cancel)
        th.start()
        dlg.show()
        self.statusBar().showMessage(f"批量截图（{label}）：共 {len(items)} 只")

    def _on_shot_progress(self, done: int, total: int):
        if self._shot_dlg is not None:
            self._shot_dlg.setMaximum(total)
            self._shot_dlg.setValue(done)

    def _on_shot_ready(self, _idx: int, code: str, name: str, date: str, df):
        if self._shot_cancelled:
            return
        pm = self._chart_shot_pixmap(code, name, date, df)
        fname = f"{_shot_part(code)}_{_shot_part(name)}_{_shot_part(date)}.png"
        path = os.path.join(self._shot_dir(), fname)
        if pm.save(path, "PNG"):
            self._shot_saved += 1
        else:
            self._shot_failed += 1
            self._shot_fail_msgs.append(f"{name} {code}（保存失败）")
        if self._shot_dlg is not None:
            self._shot_dlg.setLabelText(f"正在截图：{name} {code}")

    def _on_shot_problem(self, _idx: int, who: str, msg: str):
        self._shot_failed += 1
        if len(self._shot_fail_msgs) < 20:
            self._shot_fail_msgs.append(f"{who}（{msg}）")

    def _on_shot_cancel(self):
        self._shot_cancelled = True
        if self._shot_thread is not None:
            self._shot_thread.stop()
        self.statusBar().showMessage("已取消批量截图")

    def _on_shot_finished(self):
        th = self._shot_thread
        self._shot_thread = None
        if th is not None:
            th.deleteLater()
        if self._shot_dlg is not None:
            self._shot_dlg.close()
            self._shot_dlg = None
        verb = "已取消批量截图" if self._shot_cancelled else "批量截图完成"
        msg = (f"{verb}（{self._shot_label}）：成功 {self._shot_saved} 张，"
               f"失败 {self._shot_failed} 只，目录：{self._shot_dir()}")
        self.statusBar().showMessage(msg)
        if self._shot_failed or self._shot_cancelled:
            detail = "\n".join(self._shot_fail_msgs[:10])
            text = msg + (f"\n\n失败明细：\n{detail}" if detail else "")
            QMessageBox.information(self, "批量截图", text)

    def _chart_shot_pixmap(self, code: str, name: str, date: str, df) -> QPixmap:
        """按当前配色，用离屏图表渲染一张该股的日K图。"""
        shot = KLineChart()
        shot.resize(max(960, self.chart.width()), max(600, self.chart.height()))
        shot.set_bg(self.chart.bg_color())
        up, down = self.chart.updown_colors()
        shot.set_updown_colors(up, down)
        periods, colors = self.chart.ma_config()
        shot.set_ma_config(periods, colors, self.chart.ma_width())
        shot.set_draw_colors(self.chart.draw_colors())
        rr = self.chart.rr_colors()
        shot.set_rr_colors(rr["profit_color"], rr["loss_color"],
                           rr["entry_color"])
        fam, size, color = self.chart.text_style()
        shot.set_text_style(fam, size, color)
        shot.set_drawings(_load_drawings(code))
        shot.set_data(code, name, df, date)
        # 截图统一截到命中日后 5 个交易日
        shot.reveal_through(REVEAL_AFTER_BARS)
        pm = shot.grab()
        shot.deleteLater()
        return pm

    def closeEvent(self, event):
        if self._crit_dlg is not None:
            self._crit_dlg.close()
        if self._stats_thread is not None and self._stats_thread.isRunning():
            self._stats_thread.stop()
            self._stats_thread.wait(3000)
        if self._shot_thread is not None and self._shot_thread.isRunning():
            self._shot_thread.stop()
            self._shot_thread.wait(3000)
        self.settings.setValue("win_geometry", self.saveGeometry())
        self.settings.setValue("splitter_state", self._splitter.saveState())
        if self._cur_draw_code:
            _save_drawings(self._cur_draw_code, self.chart.drawings())
        if self._screener and self._screener.isRunning():
            self._screener.stop()
            self._screener.wait(3000)
        if self._probe is not None and self._probe.isRunning():
            # 交易日探测是短请求，最多等 4 秒，避免线程未结束就被销毁
            self._probe.wait(4000)
        if self._day_thread is not None and self._day_thread.isRunning():
            # 日K请求最长约 10 秒，先等一会儿，仍未结束就强制收掉，避免退出崩溃
            self._day_thread.wait(3000)
            if self._day_thread.isRunning():
                self._day_thread.terminate()
                self._day_thread.wait(500)
        event.accept()


def main():
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setFont(QFont("Microsoft YaHei", 9))
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
