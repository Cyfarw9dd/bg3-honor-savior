#!/usr/bin/env python3
"""BG3 荣誉模式存档备份 — PySide6 GUI（荣誉救星）

复用 ~/bin/bg3-honour-backup.py 的全部核心逻辑(单一事实源, 与 CLI/守护/systemd
共用同一份代码, 改动即时同步); GUI 层只做展示与交互:
  - 备份列表(带存档自带 HonourMode.WebP 截图缩略图)
  - 详情面板: 大缩略图 / 角色 / 地点 / md5 一致性 / 每备份备注(_notes.json)
  - 立即备份 / 恢复(含游戏运行拦截与 _replaced 回收站安全确认) / 删除 / 刷新
  - 托盘常驻: 关窗收进托盘, 托盘菜单退出
  - 修复 TUI 的已知缺口: 存档被团灭删除后仍列出备份, 可直接恢复重建

运行: python3 savior.py   (或 chmod +x 后 ./savior.py)
依赖: PySide6(系统已装 6.12) + Python 3.14+(stdlib compression.zstd)
快捷键: F5 刷新 | B 立即备份 | R 恢复选中 | Del 删除选中
"""
import hashlib
import io
import json
import shutil
import struct
import subprocess
import sys
import time
import os
from argparse import Namespace
from datetime import datetime
from importlib import util as importutil

from PySide6 import QtCore, QtGui, QtWidgets
from compression import zstd as _zstd

# 跟随 KDE/Breeze: 从终端或非会话环境启动时没有平台主题, 显式请求 KDE 的
# (plasma-integration 带来: Breeze 控件样式 + 系统配色方案/字体/图标, 且跟随
#  Plasma 主题切换实时更新; setdefault 不覆盖已有值, 如 qt6ct 用户不受影响)
os.environ.setdefault("QT_QPA_PLATFORMTHEME", "kde")


# ---------- 复用核心(与 TUI 同款加载方式) ----------

def _load_module(path, name):
    spec = importutil.spec_from_file_location(name, path)
    mod = importutil.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_HERE = os.path.dirname(os.path.abspath(__file__))
bk = _load_module(os.path.join(_HERE, "bg3-honour-backup.py"), "bk")
bki = _load_module(os.path.join(_HERE, "bg3-save-inspect.py"), "bki")

_logs = []
bk.log = lambda msg: _logs.append(str(msg))  # 收集日志供弹窗展示

LEVEL_ZH = {"WLD_Main_A": "荒野", "CTY_Main_A": "下城区"}


def level_zh(level):
    return LEVEL_ZH.get(level or "", level or "")


# ---------- .lsv 解析(照搬 TUI: md5/角色/地点, 双层缓存) ----------

_info_cache = {}     # md5 -> (角色名, 地点)
_analyze_cache = {}  # Path -> ((mtime_ns, size), (md5, info, mtime))


def _peek(data):
    """解析 .lsv 字节: 只解压 meta.lsf + SaveInfo.json"""
    out = {}
    try:
        flist_off, = struct.unpack_from("<Q", data, 8)
        num, comp = struct.unpack_from("<II", data, flist_off)
        toc = bki.lz4_decode(data[flist_off+8:flist_off+8+comp], num*272)
        for k in range(num):
            o = k*272
            name = toc[o:o+256].split(b"\x00")[0].decode("ascii", "replace")
            if name not in ("meta.lsf", "SaveInfo.json"):
                continue
            off1, off2, part, flags, size_disk, uncomp = struct.unpack_from("<IHBBII", toc, o+256)
            blob = data[off1:off1+size_disk]
            m = flags & 0x0F
            if m == 0x02:
                raw = bki.lz4_decode(blob, uncomp)
            elif m == 0x03:
                with _zstd.ZstdFile(io.BytesIO(blob)) as f:
                    raw = f.read()
            elif m == 0x01:
                import zlib
                raw = zlib.decompress(blob)
            else:
                raw = blob
            out[name] = raw
    except Exception:
        pass
    char = ""
    if "meta.lsf" in out:
        cjk = bki.cjk_strings(out["meta.lsf"])
        char = cjk[0] if cjk else ""
    level = ""
    if "SaveInfo.json" in out:
        try:
            level = json.loads(out["SaveInfo.json"]).get("Current Level", "")
        except Exception:
            pass
    return char, level


def analyze(lsv):
    """返回 (md5, (角色, 地点), mtime); 文件未变时命中缓存不再读盘"""
    st = lsv.stat()
    key = (st.st_mtime_ns, st.st_size)
    hit = _analyze_cache.get(lsv)
    if hit and hit[0] == key:
        return hit[1]
    data = lsv.read_bytes()
    md5 = hashlib.md5(data).hexdigest()
    if md5 not in _info_cache:
        _info_cache[md5] = _peek(data)
    result = (md5, _info_cache[md5], st.st_mtime)
    _analyze_cache[lsv] = (key, result)
    return result


# ---------- 状态辅助 ----------

_gr_cached, _gr_when = False, 0.0


def game_running_cached():
    global _gr_cached, _gr_when
    now = time.time()
    if now - _gr_when > 2.0:
        _gr_cached = bk.game_running()
        _gr_when = now
    return _gr_cached


_daemon_cached, _daemon_when = None, 0.0


def daemon_active():
    """systemd --user 守护是否在跑(缓存 10s, 失败不算错误)"""
    global _daemon_cached, _daemon_when
    now = time.time()
    if now - _daemon_when > 10.0:
        try:
            out = subprocess.run(
                ["systemctl", "--user", "is-active", "bg3-honour-backup.service"],
                capture_output=True, text=True, timeout=3).stdout.strip()
            _daemon_cached = (out == "active")
        except Exception:
            _daemon_cached = False
        _daemon_when = now
    return _daemon_cached


def fmt_when(ts):
    """可读时间戳: 今天/昨天/前天 HH:MM[:SS], 更早 MM月DD日"""
    t = datetime.fromtimestamp(ts)
    now = datetime.now()
    d = (now.date() - t.date()).days
    if d == 0:
        return f"今天 {t:%H:%M:%S}"
    if d == 1:
        return f"昨天 {t:%H:%M}"
    if d == 2:
        return f"前天 {t:%H:%M}"
    if t.year == now.year:
        return f"{t:%m月%d日 %H:%M}"
    return f"{t:%Y年%m月%d日}"


def fmt_stamp(name):
    try:
        return datetime.strptime(name, "%Y%m%d-%H%M%S").strftime("%m月%d日 %H:%M:%S")
    except ValueError:
        return name


def snap_total_mb(snap):
    total = sum(x.stat().st_size for x in snap.rglob("*") if x.is_file())
    return total / 1e6


def notes_path(save_name):
    return bk.BACKUP_ROOT / save_name / "_notes.json"


def load_notes(save_name):
    p = notes_path(save_name)
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def save_notes(save_name, notes):
    p = notes_path(save_name)
    p.write_text(json.dumps(notes, ensure_ascii=False, indent=1), encoding="utf-8")


def load_rows():
    """返回 (rows, live, has_save). rows: [(save_name, snap_path)] 按时间升序.
    存档被团灭删除后仍从备份区列出(可恢复重建) — 修复 TUI 的缺口."""
    saves = bk.honour_saves()
    live = None
    if saves:
        f = saves[0] / "HonourMode.lsv"
        if f.exists():
            md5, (char, level), mtime = analyze(f)
            live = dict(char=char, level=level, mtime=mtime,
                        size=f.stat().st_size, md5=md5)
        names = [s.name for s in saves]
    else:
        names = []
        if bk.BACKUP_ROOT.is_dir():
            names = sorted(d.name for d in bk.BACKUP_ROOT.iterdir()
                           if d.is_dir() and not d.name.startswith("_"))
    rows = []
    for name in names:
        rows += [(name, p) for p in bk.snapshots_for(name)]
    return rows, live, bool(saves)


def thumb_pixmap(snap, w, h):
    """存档自带 HonourMode.WebP 截图 -> 缩放 QPixmap; 没有则返回 None"""
    f = snap / "HonourMode.WebP"
    if not f.exists():
        return None
    img = QtGui.QImage(f)
    if img.isNull():
        return None
    return QtGui.QPixmap.fromImage(img).scaled(
        w, h, QtCore.Qt.KeepAspectRatio, QtCore.Qt.SmoothTransformation)


def make_app_icon():
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icon.png")
    if os.path.exists(p):
        return QtGui.QIcon(p)
    pm = QtGui.QPixmap(64, 64)
    pm.fill(QtGui.QColor("#101110"))
    p = QtGui.QPainter(pm)
    p.setPen(QtGui.QColor("#fff500"))
    f = QtGui.QFont()
    f.setPointSize(20)
    f.setBold(True)
    p.setFont(f)
    p.drawText(pm.rect(), QtCore.Qt.AlignCenter, "BG3")
    p.end()
    return QtGui.QIcon(pm)


def show_logs(parent, title):
    """把本次操作收集到的 bk 日志弹窗展示(按 emoji 分级)"""
    text = "\n".join(_logs) or "(无输出)"
    bad = any("⚠" in m or "✋" in m for m in _logs)
    box = QtWidgets.QMessageBox(parent)
    box.setIcon(QtWidgets.QMessageBox.Warning if bad else QtWidgets.QMessageBox.Information)
    box.setWindowTitle(title)
    box.setText(text)
    box.setTextInteractionFlags(QtCore.Qt.TextSelectableByMouse)
    box.exec()


class MainWindow(QtWidgets.QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("BG3 荣誉模式存档备份 — 荣誉救星")
        self.setWindowIcon(make_app_icon())
        self.resize(1040, 660)
        self.rows = []
        self.live = None
        self._has_save = False
        self._notes = {}
        self._build_ui()
        self._setup_tray()
        self.refresh(select_newest=True)

    # ---------- UI 构建 ----------

    def _build_ui(self):
        central = QtWidgets.QWidget()
        self.setCentralWidget(central)
        root = QtWidgets.QVBoxLayout(central)  # 边距/间距交给 Breeze 样式默认值

        # 头部状态
        head = QtWidgets.QGridLayout()
        head.setHorizontalSpacing(16)
        self.h_main = QtWidgets.QLabel("主控: …")
        f = self.h_main.font()
        f.setBold(True)
        self.h_main.setFont(f)
        self.h_game = QtWidgets.QLabel("游戏: …")
        self.h_daemon = QtWidgets.QLabel("守护: …")
        self.h_save = QtWidgets.QLabel("存档: …")
        self.h_bk = QtWidgets.QLabel("备份: …")
        head.addWidget(self.h_main, 0, 0)
        head.addWidget(self.h_game, 0, 1)
        head.addWidget(self.h_daemon, 0, 2)
        head.addWidget(self.h_save, 1, 0)
        head.addWidget(self.h_bk, 1, 1)
        head.setColumnStretch(0, 1)
        head.setColumnStretch(1, 1)
        head.setColumnStretch(2, 1)
        head.setVerticalSpacing(2)
        root.addLayout(head)

        # 工具栏(KDE 惯例: 动作带 Breeze 图标与快捷键)
        tb = self.addToolBar("主操作")
        tb.setMovable(False)
        self.act_backup = self._act("document-save", "立即备份(B)", "B", self.do_backup)
        self.act_restore = self._act("edit-undo", "恢复选中...(R)", "R", self.do_restore)
        self.act_delete = self._act("edit-delete", "删除选中...(Del)", "Del", self.do_delete)
        self.act_note = self._act("edit-comment", "保存备注", None, self.save_note)
        self.act_refresh = self._act("view-refresh", "刷新(F5)", "F5", self.refresh)
        for a in (self.act_backup, self.act_restore, self.act_delete,
                  self.act_note, self.act_refresh):
            tb.addAction(a)

        # 主体: 表格 + 详情(真列排版, 替代 TUI 式手工对齐文本)
        split = QtWidgets.QSplitter(QtCore.Qt.Horizontal)
        self.table = QtWidgets.QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["时间", "角色", "地点", "大小", "备注"])
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        self.table.setIconSize(QtCore.QSize(96, 54))
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.horizontalHeader().setSectionsClickable(False)
        self.table.horizontalHeader().setVisible(False)  # 无表头: 列对齐保留, 列名不占一行
        for col, wdt in ((0, 190), (1, 90), (2, 70), (3, 84)):
            self.table.horizontalHeader().resizeSection(col, wdt)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.itemSelectionChanged.connect(self._on_select)
        self.table.itemDoubleClicked.connect(lambda _item: self.do_restore())
        split.addWidget(self.table)

        detail = QtWidgets.QWidget()
        dv = QtWidgets.QVBoxLayout(detail)
        self.d_thumb = QtWidgets.QLabel("(无截图)")
        self.d_thumb.setAlignment(QtCore.Qt.AlignCenter)
        self.d_thumb.setMinimumSize(320, 180)
        self.d_thumb.setFrameShape(QtWidgets.QFrame.StyledPanel)  # 主题化边框
        dv.addWidget(self.d_thumb)
        # 详情: 标签-值 表单(KDE 惯例, 不用连接符串词)
        self.d_vals = {}
        form = QtWidgets.QFormLayout()
        form.setHorizontalSpacing(12)
        for key in ("时间", "角色", "地点", "大小", "状态", "编号"):
            v = QtWidgets.QLabel("—")
            v.setWordWrap(True)
            self.d_vals[key] = v
            form.addRow(key + ":", v)
        dv.addLayout(form)
        self.d_path = QtWidgets.QLabel("")
        self.d_path.setWordWrap(True)
        self.d_path.setTextInteractionFlags(QtCore.Qt.TextSelectableByMouse)
        fpath = self.d_path.font()
        fpath.setPointSize(max(8, fpath.pointSize() - 1))
        self.d_path.setFont(fpath)
        dv.addWidget(self.d_path)
        dv.addWidget(QtWidgets.QLabel("备注:"))
        self.d_note = QtWidgets.QPlainTextEdit()
        self.d_note.setPlaceholderText("给这个备份留一句话(如: 打最终战前 / 拿到铭盾后)…")
        self.d_note.setMaximumHeight(64)
        dv.addWidget(self.d_note)
        dv.addStretch(1)
        detail_scroll = QtWidgets.QScrollArea()  # 溢出走滚动条, 杜绝控件叠压
        detail_scroll.setWidgetResizable(True)
        detail_scroll.setWidget(detail)
        detail_scroll.setFrameShape(QtWidgets.QFrame.NoFrame)
        split.addWidget(detail_scroll)
        split.setStretchFactor(0, 1)
        split.setStretchFactor(1, 1)
        split.setSizes([560, 460])
        root.addWidget(split, 1)

        # 事件(动作已在工具栏里挂好 triggered + shortcut)

        self.statusBar().showMessage(
            "提示：F5 刷新，B 立即备份，R 恢复，Del 删除；双击列表项恢复；关窗收进托盘")

    def _act(self, icon_name, text, shortcut, slot):
        a = QtGui.QAction(QtGui.QIcon.fromTheme(icon_name), text, self)
        if shortcut:
            a.setShortcut(QtGui.QKeySequence(shortcut))
        a.triggered.connect(slot)
        return a

    def _setup_tray(self):
        self.tray = None
        if not QtWidgets.QSystemTrayIcon.isSystemTrayAvailable():
            return
        self.tray = QtWidgets.QSystemTrayIcon(make_app_icon(), self)
        menu = QtWidgets.QMenu()
        a_show = QtGui.QAction("显示主窗口", menu)
        a_backup = QtGui.QAction("立即备份", menu)
        a_quit = QtGui.QAction("退出", menu)
        a_show.triggered.connect(self._show_window)
        a_backup.triggered.connect(self.do_backup)
        a_quit.triggered.connect(QtWidgets.QApplication.instance().quit)
        menu.addAction(a_show)
        menu.addAction(a_backup)
        menu.addSeparator()
        menu.addAction(a_quit)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._tray_activated)
        self.tray.show()

    def _tray_activated(self, reason):
        if reason == QtWidgets.QSystemTrayIcon.DoubleClick:
            self._show_window()

    def _show_window(self):
        self.show()
        self.raise_()
        self.activateWindow()

    def closeEvent(self, event):
        if self.tray is not None and self.tray.isVisible():
            self.hide()
            self.tray.showMessage("荣誉救星", "已收进托盘 — 双击托盘图标恢复显示")
            event.ignore()
        else:
            event.accept()

    # ---------- 数据与展示 ----------

    def refresh(self, select_newest=False):
        self.rows, self.live, self._has_save = load_rows()
        cur = self.current_row()
        self._rebuild_header()
        self._notes_by_name = {}
        self.table.setRowCount(len(self.rows))
        live_md5 = self.live["md5"] if self.live else None
        for i, (name, snap) in enumerate(self.rows):
            f = snap / "HonourMode.lsv"
            if f.exists():
                md5, (char, level), mtime = analyze(f)
                when = fmt_when(mtime)
            else:
                md5, (char, level), mtime = None, ("", ""), None
                when = fmt_stamp(snap.name)
            try:
                mb = snap_total_mb(snap)
            except Exception:
                mb = 0.0
            notes = self._notes_by_name.setdefault(name, load_notes(name))
            cells = [QtWidgets.QTableWidgetItem(when),
                     QtWidgets.QTableWidgetItem(char or "—"),
                     QtWidgets.QTableWidgetItem(level_zh(level) or "—"),
                     QtWidgets.QTableWidgetItem(f"{mb:.1f} MB"),
                     QtWidgets.QTableWidgetItem(notes.get(snap.name, ""))]
            cells[3].setTextAlignment(QtCore.Qt.AlignRight | QtCore.Qt.AlignVCenter)
            pm = thumb_pixmap(snap, 96, 54)
            if pm is not None:
                cells[0].setIcon(QtGui.QIcon(pm))
            is_cur = md5 is not None and md5 == live_md5
            for col, it in enumerate(cells):
                if is_cur:
                    font = it.font()
                    font.setBold(True)
                    it.setFont(font)
                    it.setForeground(QtGui.QBrush(self.palette().link()))
                self.table.setItem(i, col, it)
        if len(self.rows) > 0 and (select_newest or cur is None):
            self.table.selectRow(len(self.rows) - 1 if select_newest else 0)
        elif cur is not None and cur < len(self.rows):
            self.table.selectRow(cur)
        else:
            self._on_select()

    def _rebuild_header(self):
        if self.live:
            self.h_main.setText(
                f"主控: {self.live['char'] or '?'}    地点: {level_zh(self.live['level']) or '?'}")
            self.h_save.setText(
                f"存档写入: {fmt_when(self.live['mtime'])} ({self.live['size']/1e6:.1f}MB)")
        else:
            self.h_main.setText("主控: (未找到存档 — 团灭后被删? 可从下方备份恢复)")
            self.h_save.setText("存档: 无")
        run = game_running_cached()
        self.h_game.setText("游戏: 运行中(恢复需先退出) 🎮" if run else "游戏: 未运行")
        total_mb = sum(snap_total_mb(p) for _, p in self.rows) if self.rows else 0
        self.h_bk.setText(f"备份: {len(self.rows)} 份, 共 {total_mb:.0f}MB (上限 {bk.KEEP} 份)")
        self.h_daemon.setText(
            "守护: 运行中 ✓" if daemon_active()
            else "守护: 未运行 (systemctl --user start bg3-honour-backup)")

    def current_row(self):
        i = self.table.currentRow()
        return i if 0 <= i < len(self.rows) else None

    def _on_select(self):
        i = self.current_row()
        if i is None:
            self.d_thumb.clear()
            self.d_thumb.setText("(无截图)")
            for v in self.d_vals.values():
                v.setText("—")
            self.d_path.setText("")
            self.d_note.setPlainText("")
            return
        name, snap = self.rows[i]
        pm = thumb_pixmap(snap, 400, 225)
        if pm is not None:
            self.d_thumb.setPixmap(pm)
        else:
            self.d_thumb.clear()
            self.d_thumb.setText("(该备份无 WebP 截图)")
        f = snap / "HonourMode.lsv"
        is_cur = False
        if f.exists():
            md5, (char, level), mtime = analyze(f)
            when = fmt_when(mtime)
            is_cur = bool(self.live and md5 == self.live.get("md5"))
        else:
            char, level = "", ""
            when = f"{fmt_stamp(snap.name)} (缺少 .lsv)"
        self.d_vals["时间"].setText(when)
        self.d_vals["角色"].setText(char or "—")
        self.d_vals["地点"].setText(level_zh(level) or "—")
        self.d_vals["大小"].setText(f"{snap_total_mb(snap):.1f} MB")
        self.d_vals["状态"].setText("当前存档内容" if is_cur else "—")
        self.d_vals["编号"].setText(f"{i+1} / {len(self.rows)}")
        self.d_path.setText(str(snap))
        self._notes = load_notes(name)
        self.d_note.setPlainText(self._notes.get(snap.name, ""))

    # ---------- 操作 ----------

    def do_backup(self):
        if not bk.honour_saves():
            QtWidgets.QMessageBox.warning(self, "立即备份", "未找到荣誉模式存档, 无可备份")
            return
        _logs.clear()
        self.statusBar().showMessage("正在备份(等待存档稳定)…")
        QtWidgets.QApplication.setOverrideCursor(QtCore.Qt.WaitCursor)
        try:
            bk.cmd_backup(Namespace())
        finally:
            QtWidgets.QApplication.restoreOverrideCursor()
        show_logs(self, "备份结果")
        self.refresh(select_newest=True)
        self.statusBar().showMessage("就绪")

    def do_restore(self):
        i = self.current_row()
        if i is None:
            self.statusBar().showMessage("先在左侧选择要恢复的备份")
            return
        name, snap = self.rows[i]
        idx = [k for k, p in enumerate(bk.snapshots_for(name), 1) if p == snap]
        if not idx:
            QtWidgets.QMessageBox.warning(self, "恢复", "备份索引异常, 请刷新后重试")
            return
        warn = ""
        if game_running_cached():
            warn = "\n⚠ BG3 正在运行, 恢复会被拦截, 先退出游戏!"
        btn = QtWidgets.QMessageBox.question(
            self, "恢复确认",
            f"恢复备份 {snap.name} ?\n当前存档会移入回收站(_replaced), 恢复后 md5 校验。{warn}",
            QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No,
            QtWidgets.QMessageBox.No)
        if btn != QtWidgets.QMessageBox.Yes:
            return
        _logs.clear()
        self.statusBar().showMessage("正在恢复(移动+复制+校验)…")
        QtWidgets.QApplication.setOverrideCursor(QtCore.Qt.WaitCursor)
        try:
            bk.cmd_restore(Namespace(id=None, num=idx[0], dry_run=False))
        finally:
            QtWidgets.QApplication.restoreOverrideCursor()
        show_logs(self, "恢复结果")
        self.refresh(select_newest=True)
        self.statusBar().showMessage("就绪")

    def do_delete(self):
        i = self.current_row()
        if i is None:
            self.statusBar().showMessage("先在左侧选择要删除的备份")
            return
        name, snap = self.rows[i]
        btn = QtWidgets.QMessageBox.question(
            self, "删除确认",
            f"删除备份 {snap.name} ?\n(不可恢复)",
            QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No,
            QtWidgets.QMessageBox.No)
        if btn != QtWidgets.QMessageBox.Yes:
            return
        shutil.rmtree(snap, ignore_errors=True)
        notes = load_notes(name)
        notes.pop(snap.name, None)
        save_notes(name, notes)
        self._notes = notes
        self.refresh()

    def save_note(self):
        i = self.current_row()
        if i is None:
            return
        name, snap = self.rows[i]
        notes = load_notes(name)
        text = self.d_note.toPlainText().strip()
        if text:
            notes[snap.name] = text
        else:
            notes.pop(snap.name, None)
        save_notes(name, notes)
        self._notes = notes
        self.statusBar().showMessage(f"备注已保存: {snap.name}")


def main():
    app = QtWidgets.QApplication(sys.argv)
    app.setApplicationName("bg3-honor-savior")
    QtGui.QGuiApplication.setDesktopFileName("bg3-honor-savior")  # 任务栏正确分组
    app.setQuitOnLastWindowClosed(False)  # 关窗收托盘, 退出走托盘菜单
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
