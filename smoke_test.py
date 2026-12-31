#!/usr/bin/env python3
"""Smoke test: build the main window, load the data, save a screenshot.

Renders for real by default (the window flashes briefly), so the KDE platform theme / Breeze style get verified as well.
Usage: python3 smoke_test.py [output.png]
Note: the offscreen platform combined with QT_QPA_PLATFORMTHEME=kde is known to segfault,
consider the headless approach only when there is no display, and unset the platform theme yourself.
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
    tree = win.tree
    rows, groups = len(win.rows), tree.topLevelItemCount()
    assert rows > 0, "备份列表为空 — 数据加载失败"
    assert sum(tree.topLevelItem(i).childCount() for i in range(groups)) == rows, "树的备份行数与 rows 不一致"
    icons = sum(1 for i in range(groups) for j in range(tree.topLevelItem(i).childCount())
                if not tree.topLevelItem(i).child(j).icon(0).isNull())
    lives = list(win.live_by_name.values())
    expanded = [tree.topLevelItem(i).isExpanded() for i in range(groups)]
    assert expanded[0] and all(not e for e in expanded[1:]), f"展开状态应为最新一局展开其余收起: {expanded}"
    print(f"rows={rows}  groups={groups}  first_group={tree.topLevelItem(0).text(0)!r}  expanded={expanded}  "
          f"live_char={lives[0]['char'] if lives else None!r}  has_save={win._has_save}  thumbnails={icons}/{rows}")
    tb = win.d_thumb.geometry().bottom()
    ft = win.d_vals["时间"].geometry().top()
    assert tb <= ft + 2, f"详情区图片与表单重叠: thumb.bottom={tb} form.top={ft}"
    print(f"layout: thumb.bottom={tb} form.top={ft} (no overlap)")
    assert win.grab().save(out), f"截图保存失败: {out}"
    print(f"screenshot -> {out} ({os.path.getsize(out)} bytes)")
    first = tree.topLevelItem(0).child(0)
    tree.setCurrentItem(first)
    app.processEvents()
    print("detail[first]:", win.d_vals["时间"].text()[:40], "|", win.d_vals["状态"].text()[:20], "|", win.d_vals["编号"].text())
    last_group = tree.topLevelItem(groups - 1)
    tree.setCurrentItem(last_group.child(last_group.childCount() - 1))
    app.processEvents()
    print("detail[last]: ", win.d_vals["时间"].text()[:40], "|", win.d_vals["状态"].text()[:20], "|", win.d_vals["编号"].text())
    tree.setCurrentItem(tree.topLevelItem(0))
    app.processEvents()
    print("detail[group]:", win.d_vals["编号"].text(), "|", win.d_vals["状态"].text(), "|", win.d_live.text()[:60])
    assert not win.act_restore.isEnabled() and not win.d_note.isEnabled(), "选中组头时恢复/备注框应禁用"
    print("SMOKE_OK")


if __name__ == "__main__":
    main()
