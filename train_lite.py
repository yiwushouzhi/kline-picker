"""电脑端简化版：只保留「五分钟训练」，完整版仍用 main.py 启动。

用法：python train_lite.py
与完整版共用外观设置（QSettings）和训练数据（train_sessions.json），
在完整版里的训练进度、自选股、账户资金在这里都能看到。
"""
from __future__ import annotations

import sys

from PySide6.QtCore import QSettings
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication

from theme import (DEFAULT_ACCENT, DEFAULT_DENSITY, DEFAULT_THEME, DENSITY,
                   THEMES, build_qss)
from train_intraday import IntradayTrainDialog


def _stop_threads(dlg):
    """简化版关窗即退出，退出前收掉后台取数线程，避免 QThread 析构报错。"""
    for th in list(getattr(dlg, "_threads", [])):
        try:
            if th.isRunning():
                th.wait(1500)
                if th.isRunning():
                    th.terminate()
                    th.wait(500)
        except RuntimeError:
            pass


def main():
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setApplicationDisplayName("K线训练简化版")

    # 沿用完整版的外观设置，两个程序打开看起来一致
    settings = QSettings("StockPicker", "StockPicker")
    try:
        pt = int(settings.value("ui_font_size", 9))
    except (TypeError, ValueError):
        pt = 9
    app.setFont(QFont("Microsoft YaHei", pt))
    name = str(settings.value("ui_theme", DEFAULT_THEME))
    theme = THEMES.get(name, THEMES[DEFAULT_THEME])
    accent = str(settings.value("ui_accent", DEFAULT_ACCENT))
    density = str(settings.value("ui_density", DEFAULT_DENSITY))
    if density not in DENSITY:
        density = DEFAULT_DENSITY
    app.setStyleSheet(build_qss(theme, accent, density))

    dlg = IntradayTrainDialog(settings=settings)
    # 简化版只有这一个窗口，关掉训练窗口即退出程序
    rc = dlg.exec()
    _stop_threads(dlg)
    sys.exit(rc)


if __name__ == "__main__":
    main()
