#!/usr/bin/env python3
"""冒烟测试: 构建主窗口、加载数据、抓图保存。

默认真实渲染(窗口会短暂闪现), 这样 KDE 平台主题/Breeze 样式一并得到验证。
用法: python3 smoke_test.py [输出.png]
注意: offscreen 平台与 QT_QPA_PLATFORMTHEME=kde 的组合已知会段错误,
仅无显示环境时才考虑 headless 跑法, 且需自行 unset 平台主题。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PySide6 import QtGui, QtWidgets

import savior


def win_palette(app):
    return app.palette().color(QtGui.QPalette.Window).name()


def app_style(app):
    return app.style().objectName()


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    out = sys.argv[1] if len(sys.argv) > 1 else os.path.join(here, "screenshot.png")
    webp = "webp" in [bytes(f).decode() for f in QtGui.QImageReader.supportedImageFormats()]
    print(f"Qt WebP support: {webp}")
    app = QtWidgets.QApplication([])
    print(f"style={app.style().objectName()}  "          f"palette_window={win_palette(app)}")
    win = savior.MainWindow()
    win.show()
    app.processEvents()
    rows = len(win.rows)
    assert rows > 0, "备份列表为空 — 数据加载失败"
    assert win.table.rowCount() == rows, "表格行数与数据行数不一致"
    icons = sum(1 for i in range(rows) if not win.table.item(i, 0).icon().isNull())
    print(f"rows={rows}  live_char={win.live and win.live['char']!r}  "
          f"level={win.live and win.live['level']!r}  has_save={win._has_save}  "
          f"thumbnails={icons}/{rows}")
    tb = win.d_thumb.geometry().bottom()
    ft = win.d_vals["时间"].geometry().top()
    assert tb <= ft + 2, f"详情区图片与表单重叠: thumb.bottom={tb} form.top={ft}"
    print(f"layout: thumb.bottom={tb} form.top={ft} (no overlap)")
    assert win.grab().save(out), f"截图保存失败: {out}"
    print(f"screenshot -> {out} ({os.path.getsize(out)} bytes)")
    win.table.selectRow(0)
    app.processEvents()
    print("detail[0] :", win.d_vals["时间"].text()[:70])
    win.table.selectRow(rows - 1)
    app.processEvents()
    print("detail[-1]:", win.d_vals["状态"].text()[:70])
    print("SMOKE_OK")


if __name__ == "__main__":
    main()
