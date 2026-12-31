#!/usr/bin/env python3
"""BG3 荣誉模式存档备份 — PySide6 GUI（荣誉救星）

复用 ~/bin/bg3-honour-backup.py 的全部核心逻辑(单一事实源, 与 CLI/守护/systemd
共用同一份代码, 改动即时同步); GUI 层只做展示与交互:
  - 备份列表按局(主控角色名)分组: 组头单击展开/收起, 最新一局默认展开其余收起; 带存档自带 WebP 缩略图, 新的在前
  - 详情面板: 大缩略图 / 角色 / 地点 / md5 一致性 / 每备份备注(_notes.json)
  - 立即备份 / 恢复(含游戏运行拦截与 _replaced 回收站安全确认) / 移到回收站 / 刷新
  - 托盘常驻: 关窗收进托盘, 托盘菜单退出
  - 回到前台(从托盘点回、切窗口)自动刷新, 显示期间每 15 秒刷新一次
  - 修复 TUI 的已知缺口: 存档被团灭删除后仍列出备份, 可直接恢复重建

运行: python3 savior.py   (或 chmod +x 后 ./savior.py)
依赖: PySide6(系统已装 6.12) + Python 3.14+(stdlib compression.zstd)
快捷键: F5 刷新 | Ctrl+B 立即备份 | Ctrl+R 恢复选中 | Del 移到回收站 (Ctrl+B / Ctrl+R 为主, 单键 B / R 仍可用)
"""
import hashlib
import io
import json
import struct
import traceback
import subprocess
import sys
import time
import os
from argparse import Namespace
from pathlib import Path
from datetime import datetime
from importlib import util as importutil

from PySide6 import QtCore, QtGui, QtWidgets
from compression import zstd as _zstd

# 跟随 KDE/Breeze: 从终端或非会话环境启动时没有平台主题, 显式请求 KDE 的
# (plasma-integration 带来: Breeze 控件样式 + 系统配色方案/字体/图标, 且跟随
#  Plasma 主题切换实时更新; setdefault 不覆盖已有值, 如 qt6ct 用户不受影响)
os.environ.setdefault("QT_QPA_PLATFORMTHEME", "kde")

REFRESH_MS = 15000  # 窗口显示期间的自动刷新间隔: 列表与状态栏(游戏/守护状态)跟上现场

COL_WHEN, COL_LEVEL, COL_SIZE, COL_STATE, COL_NOTE = range(5)  # 列表各列; 角色名放在组头, 行里不再重复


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

_info_cache = {}     # md5 -> (角色名, 地点, 荣誉模式已关闭)
_analyze_cache = {}  # Path -> ((mtime_ns, size), (md5, info, mtime))


def _peek(data):
    """解析 .lsv 字节: 只解压 meta.lsf + SaveInfo.json. 返回 (角色, 地点, 荣誉模式已关闭)
    角色名读 meta.lsf 的 LeaderName 属性(任何文字都能取); 解析失败退回"第一串 CJK"的老办法"""
    char, level, honour_off = "", "", False
    try:
        out = bki.peek_entries(data, ("meta.lsf", "SaveInfo.json"))
    except Exception:
        out = {}
    if "meta.lsf" in out:
        try:
            state = bki.save_honour_state(out["meta.lsf"])
            char = state.get("leader") or ""
            honour_off = bool(state.get("single_save_disabled")) or state.get("dishonor") not in (
                None, "", "00000000-0000-0000-0000-000000000000")
        except Exception:
            cjk = bki.cjk_strings(out["meta.lsf"])
            char = cjk[0] if cjk else ""
    if "SaveInfo.json" in out:
        try:
            level = json.loads(out["SaveInfo.json"]).get("Current Level", "")
        except Exception:
            pass
    return char, level, honour_off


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


def _read_json_preserving(path):
    """读 JSON; 解析失败或顶层不是对象时把坏文件改名留证(带时间戳), 返回 None, 不静默当空"""
    err = None
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(obj, dict):
            return obj
        err = ValueError(f"顶层是 {type(obj).__name__}, 应为对象")
    except FileNotFoundError:
        return None
    except Exception as e:
        err = e
    bad = path.with_name(f"{path.name}.corrupt-{datetime.now():%Y%m%d-%H%M%S}")
    try:
        path.rename(bad)
        _logs.append(f"{path.name} 解析失败({err}), 已改名保留为 {bad.name}")
    except Exception:
        pass
    return None


def notes_path(save_name):
    return bk.BACKUP_ROOT / save_name / "_notes.json"


def load_notes(save_name):
    return _read_json_preserving(notes_path(save_name)) or {}


def save_notes(save_name, notes):
    bk.write_json(notes_path(save_name), notes)  # 原子写: 中断只会留下 .tmp, 不会有半截 JSON


def labels_path():
    return bk.BACKUP_ROOT / "_labels.json"


def load_labels():
    return _read_json_preserving(labels_path()) or {}


def save_labels(labels):
    """只在内容变化时写盘; 守护发系统通知时读它, 把存档名换成主控角色名"""
    if labels != load_labels():
        bk.write_json(labels_path(), labels)


def group_label(name, char):
    """组头显示名: 主控角色名; 取不到(英文名等)就用存档名前 8 位"""
    return char or name[:8]

def load_groups():
    """返回 (groups, has_save). groups 每项 dict(name, char, live, snaps, total_mb, newest),
    按最近活动(现场存档写入或最新快照)新的在前, snaps 也新的在前(像游戏内存档列表).
    现场存档与备份区取并集: 某局团灭后只要还有备份就仍然列出, 可直接恢复重建."""
    saves = {s.name: s for s in bk.honour_saves()}
    names = sorted(set(saves) | set(bk.backup_save_names()))
    try:  # 档案里已关闭荣誉模式的 session GUID; 读不到就当空(不影响别的功能)
        disabled = set(bk.profile_disabled_sessions())
    except Exception:
        disabled = set()
    groups, labels = [], load_labels()
    for name in names:
        live = None
        if name in saves:
            f = saves[name] / "HonourMode.lsv"
            try:  # 存档随时可能被游戏删掉(团灭)或正在写: 读不到就当没有现场存档
                if f.exists():
                    md5, (char, level, honour_off), mtime = analyze(f)
                    live = dict(char=char, level=level, mtime=mtime, honour_off=honour_off,
                                size=f.stat().st_size, md5=md5)
            except OSError:
                live = None
        snaps = list(reversed(bk.snapshots_for(name)))  # 新的在前
        char = live["char"] if live else ""
        total, newest = 0.0, live["mtime"] if live else 0.0
        snap_off = False  # 最新快照里的标记(没有现场存档时用它判断)
        for p in snaps:
            try:
                total += snap_total_mb(p)
            except Exception:
                pass
            f = p / "HonourMode.lsv"
            try:  # 快照目录可能正被守护轮转掉
                if f.exists():
                    md5, (c, _level, h_off), mtime = analyze(f)  # 文件未变时命中缓存
                    newest = max(newest, mtime)
                    if not char:
                        char = c
                    if not snap_off:
                        snap_off = h_off
            except OSError:
                pass
        # 荣誉模式已关闭: 现场存档自己说的, 或档案的 DisabledSingleSaveSessions 列了这一局
        honour_off = (live["honour_off"] if live else snap_off) or (name.split("__")[0] in disabled)
        groups.append(dict(name=name, char=char, live=live, snaps=snaps, honour_off=honour_off,
                           total_mb=total, newest=newest))
        if char and labels.get(name) != char:
            labels[name] = char
    groups.sort(key=lambda g: g["newest"], reverse=True)
    save_labels(labels)
    return groups, bool(saves)


def steam_cloud_syncing(save_name):
    """Steam 是否在云同步这一局: 用户目录下 BG3(1086940) 的 remotecache.vdf 里有这个存档名就是"""
    for p in Path.home().glob(".local/share/Steam/userdata/*/1086940/remotecache.vdf"):
        try:
            if save_name in p.read_text(encoding="utf-8", errors="ignore"):
                return True
        except Exception:
            pass
    return False


def thumb_pixmap(snap, w, h, dpr=1.0):
    """存档自带 HonourMode.WebP 截图 -> 缩放 QPixmap; 没有则返回 None.
    dpr 为目标屏幕倍率: 位图按 dpr 放大并标记, 高分屏上不糊.
    结果按 (文件, mtime, 大小, 目标尺寸, 倍率) 进 QPixmapCache: 自动刷新每 15 秒重建整棵树,
    不缓存的话每次都要重新解码全部 1920x1080 的 WebP, 主线程卡一百多毫秒"""
    f = snap / "HonourMode.WebP"
    try:
        st = f.stat()
    except OSError:
        return None
    dpr = round(dpr, 3)
    key = f"{f}|{st.st_mtime_ns}|{st.st_size}|{w}x{h}|{dpr}"
    hit = QtGui.QPixmapCache.find(key)
    if hit is not None:
        return hit
    img = QtGui.QImage(f)
    if img.isNull():
        return None
    pm = QtGui.QPixmap.fromImage(img).scaled(
        round(w * dpr), round(h * dpr),
        QtCore.Qt.AspectRatioMode.KeepAspectRatio,
        QtCore.Qt.TransformationMode.SmoothTransformation)
    pm.setDevicePixelRatio(dpr)
    QtGui.QPixmapCache.insert(key, pm)
    return pm


def make_app_icon():
    """窗口/托盘图标三级回退: 主题里的应用图标 -> 同目录 icon.png -> 主题的 view-history"""
    icon = QtGui.QIcon.fromTheme("bg3-honor-savior")
    if not icon.isNull():
        return icon
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icon.png")
    if os.path.exists(p):
        return QtGui.QIcon(p)
    return QtGui.QIcon.fromTheme("view-history")


def _settings():
    """KConfig 约定: 配置放 ~/.config/<app>rc, 不用 Qt 默认的 ~/.config/<app>/<app>.conf"""
    path = os.path.join(
        QtCore.QStandardPaths.writableLocation(
            QtCore.QStandardPaths.StandardLocation.GenericConfigLocation),
        "bg3-honor-saviorrc")
    return QtCore.QSettings(path, QtCore.QSettings.Format.IniFormat)


def show_failure(parent, title, headline, detail=None):
    """失败提示框: 一句结论 + 可展开的原始输出(默认为本次收集到的 bk 日志)"""
    box = QtWidgets.QMessageBox(parent)
    box.setIcon(QtWidgets.QMessageBox.Icon.Warning)
    box.setWindowTitle(title)
    box.setTextFormat(QtCore.Qt.TextFormat.PlainText)  # 路径/日志里的尖括号不当富文本
    box.setText(headline)
    box.setStandardButtons(QtWidgets.QMessageBox.StandardButton.Ok)
    box.setDetailedText(detail if detail is not None else "\n".join(_logs) or "(无输出)")
    box.exec()


class _RestoreWorker(QtCore.QThread):
    """在工作线程里跑核心的恢复(复制十几 MB + 校验要几秒), 主窗口保持响应; 结束时发返回码"""
    done = QtCore.Signal(int)

    def __init__(self, ns):
        super().__init__()
        self._ns = ns

    def run(self):
        try:
            rc = int(bk.cmd_restore(self._ns))
        except Exception as exc:  # 核心没接住的异常: 记为失败, 现场由 _journal 的启动恢复兜底
            _logs.append(f"恢复线程异常: {exc!r}")
            rc = 1
        self.done.emit(rc)


class _BackupWorker(QtCore.QThread):
    """在工作线程里跑核心的立即备份(等存档稳定 ≥1.5 s + 复制), 主窗口不卡; done 带 None 或 (标题, 详情)"""
    done = QtCore.Signal(object)

    def __init__(self, ns):
        super().__init__()
        self._ns = ns

    def run(self):
        try:
            bk.cmd_backup(self._ns)
            self.done.emit(None)
        except Exception as exc:
            self.done.emit((f"备份时出错: {exc}", traceback.format_exc() + "\n".join(_logs)))


class _VerifyWorker(QtCore.QThread):
    """在工作线程里跑核心的只读体检(cmd_verify), 把标准输出收集成文本发回来"""
    done = QtCore.Signal(str)

    def run(self):
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            try:
                bk.cmd_verify(Namespace(save=None))
            except Exception as exc:
                print(f"校验出错: {exc!r}")
        self.done.emit(buf.getvalue())


class GroupTree(QtWidgets.QTreeWidget):
    """按局分组的备份列表: 组头单击即展开/收起(点在展开箭头上由 QTreeView 自己处理, 这里不重复切换)"""

    def mousePressEvent(self, event):
        if event.button() != QtCore.Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)  # 右键/中键只交给 QTreeView, 不切换展开
        pos = event.position().toPoint()
        index = self.indexAt(pos)
        super().mousePressEvent(event)  # 先让 QTreeView 完成选中, 再切换展开
        if index.isValid() and not index.parent().isValid() and pos.x() >= self.indentation():
            item = self.itemAt(pos)
            if item is not None:
                item.setExpanded(not item.isExpanded())


class MainWindow(QtWidgets.QMainWindow):
    def __init__(self):
        super().__init__()
        self._thumb_dpr = self.devicePixelRatioF()
        self.setWindowTitle("荣誉救星")
        self.setWindowIcon(make_app_icon())
        self.resize(1040, 660)
        geo = _settings().value("window/geometry")
        if isinstance(geo, QtCore.QByteArray):
            self.restoreGeometry(geo)  # 回读失败或几何损坏时保持默认尺寸
        self.rows = []  # 备份行 [(存档名, 快照路径)], 按树的显示顺序
        self.groups = []  # 按局分组, 最近活动的在前
        self.live_by_name = {}  # 存档名 -> 现场存档信息; 某一局不在里面就是团灭了
        self._expanded = {}  # 用户展开/收起过的局(存档名 -> bool), 没碰过的按默认
        self._rebuilding = False
        self._busy = False  # 恢复进行中: 不刷新、不关窗、不退出、动作全禁用
        self._worker = None
        self._recovery_notes = []
        try:
            self._recovery_notes = bk.recover_journal()  # 上次断电/被杀没做完的恢复, 先复原再说
        except Exception as exc:  # 复原本身出错不能挡住 GUI 启动: 这正是最需要它的时候
            self._recovery_notes = [f"启动时复原上次未竟的恢复出错: {exc!r}。请检查备份区的 _journal/ 目录。"]
        self._has_save = False
        self._notes = {}
        self._note_target = None  # 备注框里的文字属于哪一份备份 (存档名, 快照路径); 组头/无选中时为 None
        self._note_dirty = False  # 备注框有用户输入且还没写盘
        self._note_loading = False  # 正在由程序设值(切行/刷新时加载备注), 不算用户输入
        self._tip_box = None
        self._total_mb = 0.0
        self._build_ui()
        self._setup_tray()
        self.act_show_sb.setChecked(_settings().value("ui/statusbar", True, type=bool))
        self.refresh(select_newest=True)
        QtWidgets.QApplication.instance().aboutToQuit.connect(self._save_state)
        self._timer = QtCore.QTimer(self)
        self._timer.setInterval(REFRESH_MS)
        self._timer.timeout.connect(self._auto_refresh)
        self._timer.start()

    # ---------- UI 构建 ----------

    def _build_ui(self):
        # 工具栏(KDE 惯例: Breeze 图标 + 文字; 按钮样式跟随平台主题, 不按样式名猜)
        tb = self.addToolBar("主操作")
        tb.setMovable(False)
        hint = self.style().styleHint(QtWidgets.QStyle.StyleHint.SH_ToolButtonStyle, None, self)
        tb.setToolButtonStyle(QtCore.Qt.ToolButtonStyle(hint))
        self.act_backup = self._act("backup", "立即备份", ("Ctrl+B", "B"), self.do_backup)  # Ctrl 为主, 单键为兼容保留
        self.act_restore = self._act("document-revert", "恢复…", ("Ctrl+R", "R"), self.do_restore)  # 同上
        self.act_delete = self._act("trash-empty", "移到回收站…",
                                    QtGui.QKeySequence.StandardKey.Delete, self.do_delete)
        self.act_refresh = self._act("view-refresh", "刷新",
                                     QtGui.QKeySequence.StandardKey.Refresh, self.refresh)
        self._restore_tip = self.act_restore.toolTip()
        for a in (self.act_backup, self.act_restore, self.act_refresh):  # 备注自动保存, 不设"保存备注"动作
            tb.addAction(a)
        tb.addSeparator()  # 移到回收站是唯一会移除内容的动作, 单独隔在末尾
        tb.addAction(self.act_delete)
        spacer = QtWidgets.QWidget(tb)  # 把汉堡按钮推到工具栏最右端
        pol = spacer.sizePolicy()
        pol.setHorizontalPolicy(QtWidgets.QSizePolicy.Policy.Expanding)
        spacer.setSizePolicy(pol)
        tb.addWidget(spacer)
        hb = QtWidgets.QToolButton(tb)
        hb.setIcon(QtGui.QIcon.fromTheme("application-menu"))
        hb.setPopupMode(QtWidgets.QToolButton.ToolButtonPopupMode.InstantPopup)
        hb.setToolButtonStyle(QtCore.Qt.ToolButtonStyle.ToolButtonIconOnly)
        hb.setText("菜单")
        hb.setToolTip("菜单")  # 读屏与提示用; 按钮本身只显示图标
        menu = QtWidgets.QMenu(hb)
        self.act_show_sb = menu.addAction("显示状态栏(&A)")
        self.act_show_sb.setCheckable(True)
        self.act_show_sb.setChecked(True)
        self.act_show_sb.toggled.connect(self.statusBar().setVisible)
        menu.addAction("校验所有备份…").triggered.connect(self.do_verify)
        menu.addSeparator()
        menu.addAction("关于 荣誉救星").triggered.connect(lambda: QtWidgets.QMessageBox.about(
            self, "关于 荣誉救星",
            "<p><b>荣誉救星</b></p><p>BG3 荣誉模式存档备份工具(PySide6)</p>"))
        hb.setMenu(menu)
        self._hb = hb
        tb.addWidget(hb)
        a_menu = QtGui.QAction("菜单", self)  # F10 = KStandardShortcut::OpenMainMenu
        a_menu.setShortcut(QtGui.QKeySequence("F10"))
        a_menu.triggered.connect(self._open_menu)
        self.addAction(a_menu)

        # 主体: 按局分组的树 + 详情(真列排版); 没有任何备份时显示占位页
        self.split = QtWidgets.QSplitter(QtCore.Qt.Horizontal)
        self.stack = QtWidgets.QStackedWidget()
        self.tree = GroupTree()
        self.tree.setHeaderLabels(["时间", "地点", "大小", "状态", "备注"])
        self.tree.setRootIsDecorated(True)
        self.tree.setExpandsOnDoubleClick(False)  # 组头双击不再切换(单击已经切换)
        self.tree.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.tree.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.tree.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tree.setIconSize(QtCore.QSize(96, 54))
        hdr = self.tree.header()
        hdr.setSectionResizeMode(COL_NOTE, QtWidgets.QHeaderView.ResizeMode.Stretch)  # 备注列吃掉剩余宽度
        hdr.setSectionsClickable(False)
        # 其余四列固定宽度: 按最长文案的字体度量算一次, 不随内容变. 自适应列宽会在展开、刷新时重排, 看着像界面在跳
        fm = self.tree.fontMetrics()
        opt = QtWidgets.QStyleOptionViewItem()
        opt.rect = QtCore.QRect(0, 0, 1000, 60)
        opt.decorationSize = self.tree.iconSize()
        opt.features = QtWidgets.QStyleOptionViewItem.ViewItemFeature.HasDecoration
        opt.text = "x"
        opt.fontMetrics = fm
        # 备份行文字的起点: 根箭头与子行各占一级缩进, 再加缩略图(96)及其样式留白
        text_x = 2 * self.tree.indentation() + self.style().subElementRect(
            QtWidgets.QStyle.SubElement.SE_ItemViewItemText, opt, self.tree).x()
        pad = 2 * (self.style().pixelMetric(QtWidgets.QStyle.PixelMetric.PM_FocusFrameHMargin, None, self.tree) + 1) + 6
        widths = {
            COL_WHEN: text_x + fm.horizontalAdvance("2025年12月30日") + pad,  # fmt_when 最长的格式
            COL_LEVEL: fm.horizontalAdvance("下城区") + pad,  # 未登记的关卡显示内部名, 放不下时尾部省略, 完整名在提示里
            COL_SIZE: fm.horizontalAdvance("15.6 MB") + pad,
            COL_STATE: max(fm.horizontalAdvance("现场存档 今天 23:59:59"),  # 组头状态的两种最长文案
                           fm.horizontalAdvance("无现场存档, 可恢复重建")) + pad,
        }
        for col, wdt in widths.items():
            hdr.setSectionResizeMode(col, QtWidgets.QHeaderView.ResizeMode.Fixed)
            hdr.resizeSection(col, wdt)
        # 备注列(Stretch)在空间不足时保底 100 不再缩; 树的最小宽度按此留足, 否则会出横向滚动条
        self.tree.setMinimumWidth(sum(widths.values()) + 100 + 16)
        self.tree.setAlternatingRowColors(True)
        self.tree.setWordWrap(False)
        self.tree.setAnimated(True)  # 展开/收起有高度过渡, 不是瞬间跳变
        self.tree.currentItemChanged.connect(lambda *_: self._on_select())
        self.tree.itemDoubleClicked.connect(self._on_double_click)
        self.tree.itemExpanded.connect(lambda item: self._record_expanded(item, True))
        self.tree.itemCollapsed.connect(lambda item: self._record_expanded(item, False))
        self.stack.addWidget(self.tree)

        ph = QtWidgets.QWidget()
        pv = QtWidgets.QVBoxLayout(ph)
        pv.addStretch(1)
        self.ph_icon = QtWidgets.QLabel()
        self.ph_icon.setPixmap(QtGui.QIcon.fromTheme("view-history").pixmap(QtCore.QSize(96, 96)))
        self.ph_icon.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        pv.addWidget(self.ph_icon)
        self.ph_title = QtWidgets.QLabel("还没有备份")
        f = self.ph_title.font()
        f.setPointSizeF(f.pointSizeF() * 1.35)
        f.setWeight(QtGui.QFont.Weight.DemiBold)
        self.ph_title.setFont(f)
        self.ph_title.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        pv.addWidget(self.ph_title)
        self.ph_text = QtWidgets.QLabel()
        self.ph_text.setWordWrap(True)  # 不换行的话最小宽度 = 全文宽度, 左栏拉不窄
        self.ph_text.setAlignment(QtCore.Qt.AlignmentFlag.AlignHCenter)
        # 说明限宽约 30 个字宽(按字体度量算, 不写像素), 超出换行
        self.ph_text.setMaximumWidth(30 * QtGui.QFontMetrics(self.ph_text.font()).horizontalAdvance("M"))
        text_row = QtWidgets.QHBoxLayout()  # 两侧伸缩 -> 居中. 不能给 addWidget 传对齐标志:
        text_row.addStretch(1)              # 带对齐的项布局不按 heightForWidth 给高度, 换行文字会被裁
        text_row.addWidget(self.ph_text)
        text_row.addStretch(1)
        pv.addLayout(text_row)
        pv.addItem(QtWidgets.QSpacerItem(  # 说明与按钮之间隔一行, 比行距大
            0, QtGui.QFontMetrics(self.ph_text.font()).lineSpacing(),
            QtWidgets.QSizePolicy.Policy.Minimum, QtWidgets.QSizePolicy.Policy.Minimum))
        self.ph_btn = QtWidgets.QPushButton()
        self.ph_btn.clicked.connect(self._placeholder_action)
        btn_row = QtWidgets.QHBoxLayout()  # 两侧伸缩: 按钮保持自然宽度并居中, 不横贯整栏
        btn_row.addStretch(1)
        btn_row.addWidget(self.ph_btn)
        btn_row.addStretch(1)
        pv.addLayout(btn_row)
        pv.addStretch(1)
        self.stack.addWidget(ph)
        self.split.addWidget(self.stack)

        detail = QtWidgets.QWidget()
        dv = QtWidgets.QVBoxLayout(detail)
        self.d_thumb = QtWidgets.QLabel("(无截图)")
        self.d_thumb.setAlignment(QtCore.Qt.AlignCenter)
        self.d_thumb.setMinimumSize(320, 180)
        dv.addWidget(self.d_thumb)
        # 详情: 标签-值 表单(KDE 惯例, 不用连接符串词); 间距交给样式默认值
        self.d_vals = {}
        form = QtWidgets.QFormLayout()
        # 值列吃掉整列宽度(Breeze 默认只给 sizeHint 宽, 换行的值标签会被裁成一行高)
        form.setFieldGrowthPolicy(QtWidgets.QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        for key in ("时间", "角色", "地点", "大小", "状态", "编号"):
            v = QtWidgets.QLabel("—")
            v.setWordWrap(True)
            self.d_vals[key] = v
            form.addRow(key + ":", v)
        self.d_live = QtWidgets.QLabel("—")  # 现场存档不属于任何一份备份, 单独一行
        self.d_live.setWordWrap(True)
        form.addRow("现场存档:", self.d_live)
        dv.addLayout(form)
        self.d_path = QtWidgets.QLabel("")
        self.d_path.setWordWrap(True)
        self.d_path.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        self.d_path.setFont(QtGui.QFontDatabase.systemFont(
            QtGui.QFontDatabase.SystemFont.SmallestReadableFont))
        dv.addWidget(self.d_path)
        dv.addWidget(QtWidgets.QLabel("备注:"))
        self.d_note = QtWidgets.QPlainTextEdit()
        self.d_note.setPlaceholderText("给这个备份留一句话, 停下就自动保存(如: 打最终战前 / 拿到铭盾后)")
        self._note_timer = QtCore.QTimer(self)  # 停止输入片刻后自动保存; 切换选中/刷新/关窗时由 _flush_note 立刻保存
        self._note_timer.setSingleShot(True)
        self._note_timer.setInterval(800)
        self._note_timer.timeout.connect(self._flush_note)
        self.d_note.textChanged.connect(self._on_note_changed)
        # 可视高度 = 3 行 + 边框 + 文档边距(少算 documentMargin 会裁掉第 3 行底边)
        self.d_note.setMaximumHeight(
            3 * QtGui.QFontMetrics(self.d_note.font()).lineSpacing()
            + 2 * (self.d_note.frameWidth() + self.d_note.document().documentMargin()))
        dv.addWidget(self.d_note)
        dv.addStretch(1)
        detail_scroll = QtWidgets.QScrollArea()  # 溢出走滚动条, 杜绝控件叠压
        detail_scroll.setWidgetResizable(True)
        detail_scroll.setWidget(detail)
        detail_scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.split.addWidget(detail_scroll)
        self.split.setStretchFactor(0, 1)
        self.split.setStretchFactor(1, 1)
        self.split.setSizes([660, 380])  # 列表要放得下固定列 + 备注列; 详情面板 380 够放大截图
        st = _settings().value("window/splitter")
        if isinstance(st, QtCore.QByteArray):
            self.split.restoreState(st)  # 回读失败则保持上面的默认
        self.setCentralWidget(self.split)  # 列表/详情直接贴住工具栏与状态栏

        # 状态栏: 左侧留给临时消息, 永久部件常驻右端(图标用 dialog-ok/dialog-warning: 灰色对勾/橙色三角;
        # 主题里的 state-ok/state-warning 是云朵形状, 像同步状态)
        sb = self.statusBar()
        self.s_save, self.s_save_i, self.s_save_t = self._status_item("dialog-warning")
        self.s_game, self.s_game_i, self.s_game_t = self._status_item("dialog-ok")
        self.s_daemon, self.s_daemon_i, self.s_daemon_t = self._status_item("dialog-ok")
        self.s_count = QtWidgets.QLabel()
        for w in (self.s_save, self.s_game, self.s_daemon, self.s_count):
            sb.addPermanentWidget(w)

    def _act(self, icon_name, text, shortcut, slot):
        """建动作: 主题图标 + 标签 + 快捷键, 提示为 '标签 (快捷键)'.
        shortcut 可为 None / 字符串 / (主快捷键, 兼容保留的单键) 这样的序列 / QKeySequence.StandardKey"""
        a = QtGui.QAction(QtGui.QIcon.fromTheme(icon_name), text, self)
        if isinstance(shortcut, QtGui.QKeySequence.StandardKey):
            keys = QtGui.QKeySequence.keyBindings(shortcut)
        elif shortcut is not None:
            keys = [QtGui.QKeySequence(k) for k in (shortcut if isinstance(shortcut, (tuple, list)) else (shortcut,))]  # 序列: 单键为兼容保留, 第一个进提示
        else:
            keys = []
        if keys:
            a.setShortcuts(keys)
        key = a.shortcut().toString(QtGui.QKeySequence.SequenceFormat.NativeText)
        a.setToolTip(f"{text} ({key})" if key else text)
        a.triggered.connect(slot)
        return a

    def _status_item(self, icon_name):
        """状态栏永久部件: 16px 主题图标 + 文字; 返回 (部件, 图标, 文字)"""
        widget = QtWidgets.QWidget()
        lay = QtWidgets.QHBoxLayout(widget)
        lay.setContentsMargins(0, 0, 0, 0)
        icon_label = QtWidgets.QLabel()
        icon_label.setPixmap(QtGui.QIcon.fromTheme(icon_name).pixmap(QtCore.QSize(16, 16)))
        text_label = QtWidgets.QLabel()
        lay.addWidget(icon_label)
        lay.addWidget(text_label)
        return widget, icon_label, text_label

    def _setup_tray(self):
        self.tray = None
        if not QtWidgets.QSystemTrayIcon.isSystemTrayAvailable():
            return
        self.tray = QtWidgets.QSystemTrayIcon(make_app_icon(), self)
        self.tray.setToolTip("荣誉救星")
        menu = QtWidgets.QMenu(self)  # 带 parent, 防止被回收
        a_show = QtGui.QAction(QtGui.QIcon.fromTheme("window-restore"), "显示主窗口", menu)
        a_quit = QtGui.QAction(QtGui.QIcon.fromTheme("application-exit"), "退出(&Q)", self)
        # 标准键在缺平台主题的环境里可能为空; setShortcuts([]) 会静默丢掉快捷键, 所以兜底
        a_quit.setShortcuts(QtGui.QKeySequence.keyBindings(QtGui.QKeySequence.StandardKey.Quit)
                            or [QtGui.QKeySequence("Ctrl+Q")])
        a_quit.setToolTip(f"退出 ({a_quit.shortcut().toString(QtGui.QKeySequence.SequenceFormat.NativeText)})")
        a_show.triggered.connect(self._show_window)
        a_quit.triggered.connect(self._quit)
        menu.addAction(a_show)
        menu.addAction(self.act_backup)  # 复用工具栏动作: 同图标/快捷键/禁用状态
        menu.addSeparator()
        self.addAction(a_quit)  # 快捷键要挂在主窗口上下文才会触发, 只挂在未显示的菜单上无效
        menu.addAction(a_quit)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._tray_activated)
        self.tray.show()

    def _tray_activated(self, reason):
        # Plasma 左键发 Trigger 再发 Trigger(不是 DoubleClick), 两种都接
        if reason in (QtWidgets.QSystemTrayIcon.ActivationReason.Trigger,
                      QtWidgets.QSystemTrayIcon.ActivationReason.DoubleClick):
            self._show_window()

    def _quit(self):
        if self._busy:
            self._notify("操作正在进行, 完成后再退出")
            return
        self._flush_note()
        QtWidgets.QApplication.instance().quit()

    def _show_window(self):
        self.show()
        self.raise_()
        self.activateWindow()
        self._auto_refresh()  # 窗口本就可见(最小化/被遮挡)时 show() 不触发 showEvent

    def _auto_refresh(self):
        """显示中且没有模态对话框时刷新; 操作进行中事件循环被阻塞, 定时器不会插进来"""
        if (self.isVisible() and not self.isMinimized() and not self._busy
                and QtWidgets.QApplication.activeModalWidget() is None):
            self.refresh()

    def _save_state(self):
        st = _settings()
        st.setValue("window/geometry", self.saveGeometry())
        st.setValue("window/splitter", self.split.saveState())
        st.setValue("ui/statusbar", self.act_show_sb.isChecked())

    def _open_menu(self):
        self._hb.showMenu()

    def _placeholder_action(self):
        self.do_backup() if self._has_save else self.refresh()

    def showEvent(self, event):
        super().showEvent(event)
        if not self._busy:  # 操作进行中不重建树(只读也无谓, 还会打断状态)
            self.refresh()  # 首次 refresh 在显示之前, 显示时才知道真实倍率; 从托盘回来也要拿新数据
        if self._recovery_notes:  # 启动时复原了上次未竟的恢复, 告知用户
            notes, self._recovery_notes = self._recovery_notes, []
            box = QtWidgets.QMessageBox(self)
            box.setWindowTitle("上次未完成的恢复已处理")
            box.setIcon(QtWidgets.QMessageBox.Icon.Information)
            box.setText("\n".join(notes))
            box.setStandardButtons(QtWidgets.QMessageBox.StandardButton.Ok)
            box.setModal(False)
            box.show()

    def event(self, e):
        if e.type() == QtCore.QEvent.Type.DevicePixelRatioChange:
            QtCore.QTimer.singleShot(0, lambda: not self._busy and self.refresh())  # 拖到不同倍率的屏幕后整表重画; 延后避免重入
        elif e.type() == QtCore.QEvent.Type.WindowActivate:
            self._auto_refresh()  # 切回窗口就刷新, 不用按 F5
        return super().event(e)

    def closeEvent(self, event):
        if self._busy:
            self._notify("操作正在进行, 完成后再关窗口")
            event.ignore()
            return
        self._flush_note()
        self._save_state()  # 关窗收进托盘时不经过 aboutToQuit, 几何要在这里存
        if self.tray is not None and self.tray.isVisible():
            self.hide()
            event.ignore()
        else:
            event.accept()

    # ---------- 数据与展示 ----------

    def refresh(self, select_newest=None):
        """重建树. select_newest: True 选最新一局的最新一份, 存档名 选该局最新一份, None 按身份找回原选中项"""
        self._flush_note()  # 重建会清树; 正在输入的备注先落盘(仍留在框里, 下面按身份保留)
        self._thumb_dpr = self.devicePixelRatioF()
        old_snap, old_group = self.current_snapshot(), self.current_group()  # 刷新前选中项的身份, 不是行号
        self.groups, self._has_save = load_groups()
        self.live_by_name = {g["name"]: g["live"] for g in self.groups if g["live"]}
        tree = self.tree
        tree.setUpdatesEnabled(False)
        tree.blockSignals(True)  # 重建期间的 currentItemChanged 不进 _on_select, 否则会清掉正在输入的备注
        self._rebuilding = True  # 重建期间程序设的展开/收起不记作用户偏好
        try:
            self._rebuild(select_newest, old_snap, old_group)
        except Exception as exc:
            self._notify(f"刷新出错: {exc!r}; 下次自动刷新会重试")
        finally:
            tree.blockSignals(False)
            self._rebuilding = False
            tree.setUpdatesEnabled(True)
        # 同一份重选时不发选择信号, 详情要在这里无条件刷新; 备注框只在选中的仍是刷新前那一份时才保留
        keep_note = old_snap is not None and self.current_snapshot() == old_snap
        self._on_select(keep_note=keep_note)
        self._refresh_status()
        if self._has_save:
            self.ph_text.setText("点击“立即备份”保存当前的荣誉模式存档。")
            self.ph_btn.setText("立即备份")
            self.ph_btn.setIcon(QtGui.QIcon.fromTheme("backup"))
        else:
            self.ph_text.setText("未找到荣誉模式存档。启动游戏并开始荣誉模式后，点“刷新”重新检测。")
            self.ph_btn.setText("刷新")
            self.ph_btn.setIcon(QtGui.QIcon.fromTheme("view-refresh"))
        self.stack.setCurrentIndex(0 if self.rows else 1)

    def _rebuild(self, select_newest, old_snap, old_group):
        """refresh 的主体: 清树重建; 由 refresh 负责屏蔽信号、异常兜底与状态复位"""
        tree = self.tree
        tree.clear()
        self.rows, self._total_mb, self._notes_by_name = [], 0.0, {}
        for g in self.groups:
            head = QtWidgets.QTreeWidgetItem(tree)
            head.setText(COL_WHEN, group_label(g["name"], g["char"]))
            font = head.font(COL_WHEN)
            font.setBold(True)
            head.setFont(COL_WHEN, font)
            head.setToolTip(COL_WHEN, g["name"])
            head.setText(COL_LEVEL, f"{len(g['snaps'])} 份")
            head.setText(COL_SIZE, f"{g['total_mb']:.0f} MB")
            state = f"现场存档 {fmt_when(g['live']['mtime'])}" if g["live"] else (
                "无现场存档, 可恢复重建" if g["snaps"] else "无现场存档, 也无备份")
            head.setText(COL_STATE, state)
            if g["honour_off"]:  # 状态列宽度固定, 警告放组头空着的备注列才看得全
                head.setText(COL_NOTE, "⚠ 荣誉模式已关闭")
            head.setData(COL_WHEN, QtCore.Qt.ItemDataRole.UserRole, ("group", g["name"]))
            if g["snaps"]:  # 组头用该局最新一张截图做小图标
                pm = thumb_pixmap(g["snaps"][0], 40, 22, self._thumb_dpr)
                if pm is not None:
                    head.setIcon(COL_WHEN, QtGui.QIcon(pm))
            self._total_mb += g["total_mb"]
            live_md5 = g["live"]["md5"] if g["live"] else None
            notes = self._notes_by_name.setdefault(g["name"], load_notes(g["name"]))
            for snap in g["snaps"]:
                it = QtWidgets.QTreeWidgetItem(head)
                f = snap / "HonourMode.lsv"
                honour_off = False
                if f.exists():
                    md5, (char, level, honour_off), mtime = analyze(f)
                    when = fmt_when(mtime)
                else:
                    md5, (char, level, honour_off), mtime = None, ("", "", False), None
                    when = f"{fmt_stamp(snap.name)} (缺少 .lsv)"
                try:
                    mb = snap_total_mb(snap)
                except Exception:
                    mb = 0.0
                is_cur = md5 is not None and md5 == live_md5
                it.setText(COL_WHEN, when)
                it.setText(COL_LEVEL, level_zh(level) or "—")
                it.setToolTip(COL_LEVEL, level or "")  # 列宽固定, 未登记关卡的内部名可能被省略, 完整名放提示里
                it.setText(COL_SIZE, f"{mb:.1f} MB")
                it.setText(COL_STATE, "当前存档" if is_cur else ("荣誉已关闭" if honour_off else "—"))
                it.setText(COL_NOTE, notes.get(snap.name, ""))
                it.setTextAlignment(COL_SIZE, QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter)
                pm = thumb_pixmap(snap, 96, 54, self._thumb_dpr)
                if pm is not None:
                    it.setIcon(COL_WHEN, QtGui.QIcon(pm))
                it.setData(COL_WHEN, QtCore.Qt.ItemDataRole.UserRole, ("snap", g["name"], snap))
                self.rows.append((g["name"], snap))
            # 用户没碰过的局按默认: 最新的一局展开, 其余收起; 碰过的沿用用户的选择
            head.setExpanded(self._expanded.get(g["name"], g is self.groups[0]))
        target = None
        if self.rows:
            newest = self.groups[0]
            if isinstance(select_newest, str):  # 刚备份的那一局: 选它的最新一份
                head = self._find_item((select_newest, None))
                target = head.child(0) if head is not None and head.childCount() else None
            elif select_newest:
                target = self._find_item((newest["name"], newest["snaps"][0])) if newest["snaps"] else None
            if target is None and old_snap is not None:
                target = self._find_item(old_snap)
            if target is None and old_group is not None:
                target = self._find_item((old_group, None))
            if target is None:  # 刷新前选中的那份已不在(如移到回收站): 回到最新一局的最新一份
                target = self._find_item((newest["name"], newest["snaps"][0])) if newest["snaps"] else None
        if target is not None:
            tree.setCurrentItem(target)
            parent = target.parent()
            if parent is not None:
                # setCurrentItem 会自动展开父组: 按用户记住的偏好复位, 不为了显示选中项而展开用户收起的组
                parent.setExpanded(self._expanded.get(
                    parent.data(COL_WHEN, QtCore.Qt.ItemDataRole.UserRole)[1], parent.isExpanded()))
            if parent is None or parent.isExpanded():
                tree.scrollToItem(target)
    def _find_item(self, key):
        """按身份找树项: (存档名, 快照路径) 找备份行, (存档名, None) 找组头; 找不到返回 None"""
        name, snap = key
        for i in range(self.tree.topLevelItemCount()):
            head = self.tree.topLevelItem(i)
            if head.data(COL_WHEN, QtCore.Qt.ItemDataRole.UserRole)[1] != name:
                continue
            if snap is None:
                return head
            for j in range(head.childCount()):
                it = head.child(j)
                if it.data(COL_WHEN, QtCore.Qt.ItemDataRole.UserRole)[2] == snap:
                    return it
        return None


    def _refresh_status(self):
        """状态栏永久部件; 计数用本次 refresh() 循环里累加的值"""
        run = game_running_cached()
        daemon = daemon_active()
        self.s_game_i.setPixmap(QtGui.QIcon.fromTheme(
            "dialog-warning" if run else "dialog-ok").pixmap(QtCore.QSize(16, 16)))
        self.s_game_t.setText("游戏运行中, 无法恢复" if run else "游戏未运行")
        self.s_daemon_i.setPixmap(QtGui.QIcon.fromTheme(
            "dialog-ok" if daemon else "dialog-warning").pixmap(QtCore.QSize(16, 16)))
        self.s_daemon_t.setText("守护运行中" if daemon else "守护未运行")
        self.s_daemon.setToolTip("" if daemon else "systemctl --user start bg3-honour-backup")
        self.s_count.setText(f"备份: {len(self.rows)} 份, 共 {self._total_mb:.0f} MB (上限 {bk.KEEP} 份/局)")
        self.s_save.setVisible(not self._has_save)
        # 没有备份时不再说"可从备份恢复", 与占位页文案一致
        self.s_save_t.setText("未找到游戏存档, 可从备份恢复" if self.rows else "未找到游戏存档")


    def current_group(self):
        """当前项所属的局(存档名); 没有选中项返回 None"""
        it = self.tree.currentItem()
        while it is not None and it.parent() is not None:
            it = it.parent()
        data = it.data(COL_WHEN, QtCore.Qt.ItemDataRole.UserRole) if it is not None else None
        return data[1] if data else None

    def current_snapshot(self):
        """当前选中的备份行 (存档名, 快照路径); 选中的是组头或没有选中项返回 None"""
        it = self.tree.currentItem()
        data = it.data(COL_WHEN, QtCore.Qt.ItemDataRole.UserRole) if it is not None else None
        return (data[1], data[2]) if data and data[0] == "snap" else None

    def _record_expanded(self, item, expanded):
        """记住用户对某一局的展开/收起, 自动刷新重建时沿用"""
        if self._rebuilding:
            return
        data = item.data(COL_WHEN, QtCore.Qt.ItemDataRole.UserRole)
        if data and data[0] == "group":
            self._expanded[data[1]] = expanded

    def _on_double_click(self, item, _column):
        if item.parent() is not None:  # 组头单击已切换展开, 双击不再处理
            self.do_restore()


    def _update_actions(self):
        if self._busy:  # 恢复进行中: 全部动作停用, 避免并发碰备份区
            for a in (self.act_backup, self.act_restore, self.act_delete, self.act_refresh):
                a.setEnabled(False)
            return
        """按当前项启用动作: 备份行可恢复/移到回收站; 组头只能立即备份该局; 没有选中项时恢复等禁用"""
        snap, group = self.current_snapshot(), self.current_group()
        run = game_running_cached()
        if snap is not None:
            self.act_backup.setEnabled(snap[0] in self.live_by_name)
        elif group is not None:
            self.act_backup.setEnabled(group in self.live_by_name)
        else:
            self.act_backup.setEnabled(self._has_save)
        self.act_restore.setEnabled(snap is not None and not run)
        self.act_delete.setEnabled(snap is not None)
        self.act_restore.setToolTip("游戏运行中, 无法恢复; 请先退出游戏" if (snap is not None and run) else self._restore_tip)


    def _on_select(self, keep_note=False):
        if not keep_note:  # 要切到别的项了: 先把正在输入的备注写回它原来那一份, 不能悄悄丢掉
            self._flush_note()
        self._update_actions()  # 没有选中项时下面会提前 return, 所以放在开头
        snap, group = self.current_snapshot(), self.current_group()
        g = next((x for x in self.groups if x["name"] == group), None)
        if g is None:
            self.d_thumb.clear()
            self.d_thumb.setText("(无截图)")
            for v in self.d_vals.values():
                v.setText("—")
            self.d_live.setText("—")
            self.d_path.setText("")
            self._note_target = None
            self._load_note_text("")
            self.d_note.setEnabled(False)
            return
        live = g["live"]
        if live:
            self.d_live.setText(f"{live['char'] or '?'} · {level_zh(live['level']) or '?'} · "
                                f"{fmt_when(live['mtime'])} · {live['size']/1e6:.1f} MB"
                                + ("  ⚠ 荣誉模式已关闭(存档标记)" if live['honour_off'] else ""))
        else:
            self.d_live.setText("未找到这一局的现场存档(团灭或手动删除), 可从下面的备份重建")
        if g["honour_off"]:
            self.d_live.setToolTip("这一局的荣誉模式已被关闭: 存档内 DisabledSingleSave 为真, 或档案 profile8.lsf 的\n"
                                   "DisabledSingleSaveSessions 列了它. 恢复团灭前的快照可还原存档侧标记; 档案侧标记需另行处理.")
        else:
            self.d_live.setToolTip("")
        self.d_note.setEnabled(snap is not None)
        if snap is None:  # 组头: 该局摘要
            newest = g["snaps"][0] if g["snaps"] else None
            pm = thumb_pixmap(newest, 400, 225, self._thumb_dpr) if newest else None
            if pm is not None:
                self.d_thumb.setPixmap(pm)
            else:
                self.d_thumb.clear()
                self.d_thumb.setText("(该局没有备份)")
            f = newest / "HonourMode.lsv" if newest else None
            self.d_vals["时间"].setText(fmt_when(analyze(f)[2]) if f is not None and f.exists() else "—")
            self.d_vals["角色"].setText(group_label(g["name"], g["char"]))
            self.d_vals["地点"].setText((level_zh(live["level"]) or "—") if live else "—")
            self.d_vals["大小"].setText(f"{g['total_mb']:.0f} MB")
            self.d_vals["状态"].setText("有现场存档" if live else "无现场存档")
            self.d_vals["编号"].setText(f"{len(g['snaps'])} 份")
            self.d_path.setText(str(bk.BACKUP_ROOT / g["name"]))
            self._note_target = None
            self._load_note_text("")
            return
        name, sp = snap
        f = sp / "HonourMode.lsv"
        honour_off = False
        if f.exists():
            md5, (char, level, honour_off), mtime = analyze(f)
            when = fmt_when(mtime)
            live_md5 = self.live_by_name.get(name, {}).get("md5")
            is_cur = bool(live_md5 and md5 == live_md5)
        else:
            char, level = "", ""
            when = f"{fmt_stamp(sp.name)} (缺少 .lsv)"
            is_cur = False
        pm = thumb_pixmap(sp, 400, 225, self._thumb_dpr)
        if pm is not None:
            self.d_thumb.setPixmap(pm)
        else:
            self.d_thumb.clear()
            self.d_thumb.setText("(该备份无 WebP 截图)")
        self.d_vals["时间"].setText(when)
        self.d_vals["角色"].setText(char or "—")
        self.d_vals["地点"].setText(level_zh(level) or "—")
        self.d_vals["大小"].setText(f"{snap_total_mb(sp):.1f} MB")
        self.d_vals["状态"].setText(("当前存档内容" if is_cur else "—") + ("  ⚠ 荣誉模式已关闭" if honour_off else ""))
        self.d_vals["编号"].setText(f"{g['snaps'].index(sp) + 1} / {len(g['snaps'])}")
        self.d_path.setText(str(sp))
        self._note_target = snap
        if not keep_note:
            self._notes = self._notes_by_name.get(name) or load_notes(name)
            self._load_note_text(self._notes.get(sp.name, ""))


    def _notify(self, text, msec=5000):
        """临时提示: 状态栏可见时走状态栏消息, 否则弹一个复用的非模态提示框"""
        sb = self.statusBar()
        if not sb.isHidden():
            sb.showMessage(text, msec)
            return
        if self._tip_box is None:
            self._tip_box = QtWidgets.QMessageBox(self)
            self._tip_box.setModal(False)  # 默认是模态的; 不改的话 show() 后主窗口快捷键失效
            self._tip_box.setIcon(QtWidgets.QMessageBox.Icon.Information)
            self._tip_box.setWindowTitle("荣誉救星")
            self._tip_box.setTextFormat(QtCore.Qt.TextFormat.PlainText)
            self._tip_box.setStandardButtons(QtWidgets.QMessageBox.StandardButton.Ok)
        self._tip_box.setText(text)
        self._tip_box.show()
        self._tip_box.raise_()

    # ---------- 操作 ----------

    def do_backup(self):
        if self._busy:
            return
        _logs.clear()
        scope = self.current_snapshot() or self.current_group()  # 选了备份行/组头只备份那一局, 没选则备份全部
        scope = scope[0] if isinstance(scope, tuple) else scope
        if scope is not None and scope not in self.live_by_name:
            show_failure(self, "立即备份", "这一局没有现场存档(团灭或手动删除), 没有可备份的内容。")
            return
        if not bk.honour_saves():
            show_failure(self, "立即备份", "没有找到荣誉模式存档, 没有可备份的内容。")
            return
        self._backup_ctx = (scope, {p for s in bk.honour_saves() for p in bk.snapshots_for(s.name)})
        self._busy = True
        self._update_actions()
        self.statusBar().showMessage("正在备份(等待存档稳定)…")
        QtWidgets.QApplication.setOverrideCursor(QtCore.Qt.CursorShape.WaitCursor)
        self._worker = _BackupWorker(Namespace(save=scope))
        self._worker.done.connect(self._backup_done)
        self._worker.finished.connect(self._thread_finished)
        self._worker.start()

    def _backup_done(self, error):
        """备份线程收尾: error 为 None 或 (标题, 详情)"""
        QtWidgets.QApplication.restoreOverrideCursor()
        self.statusBar().clearMessage()
        self._busy = False
        if error is not None:
            show_failure(self, "立即备份", *error)
            return
        scope, before = self._backup_ctx
        self.refresh(select_newest=scope or True)
        # cmd_backup 的返回值不可靠(快照超时放弃时仍返回 0), 以快照目录的前后差判断成败
        if {p for _, p in self.rows} - before:
            return  # 新行出现并选中即反馈, 不弹框
        if any("内容" in m for m in _logs):
            self._notify("存档内容与最近一份备份相同, 未重复创建")
            return
        if any("跳过" in m for m in _logs):
            self._notify("刚刚已生成过同一秒的备份, 未重复创建")
            return
        if any("持续写入超时" in m for m in _logs):
            show_failure(self, "立即备份",
                         "没有生成新的备份。存档持续写入超过 30 秒, 等游戏保存结束后再试一次。")
        else:
            show_failure(self, "立即备份",
                         "没有生成新的备份。" + (_logs[-1] if _logs else ""))

    def do_restore(self):
        snap = self.current_snapshot()
        if snap is None or self._busy:
            return
        name, snap = snap
        if game_running_cached():
            self._notify("游戏运行中, 无法恢复; 请先退出游戏")
            return
        idx = [k for k, p in enumerate(bk.snapshots_for(name), 1) if p == snap]
        if not idx:
            show_failure(self, "恢复备份", "备份索引异常, 请刷新后重试")
            return
        box = QtWidgets.QMessageBox(self)
        box.setIcon(QtWidgets.QMessageBox.Icon.Warning)  # 即将覆盖现场存档
        box.setWindowTitle("恢复备份")
        box.setText(f"恢复备份 {snap.name}？")
        lines = ["当前存档会先原子地换进 _replaced 回收站(任何时刻目录都是完整的), 恢复后逐文件校验, 失败自动回滚。"
                 if name in self.live_by_name else
                 "现场没有这一局的荣誉存档, 会用这份备份重建存档文件夹, 恢复后逐文件校验。"]
        if steam_cloud_syncing(name):
            lines.append("Steam Cloud 在追踪这局存档: 恢复后下次启动游戏会上传, 若 Steam 弹出冲突对话框请选择本地文件; 团灭后恢复建议先离线进游戏做一次新保存再联网。")
        box.setInformativeText(" ".join(lines))
        if not self._confirm(box, "恢复", "document-revert"):
            return
        _logs.clear()
        self._busy = True
        self._update_actions()
        self.statusBar().showMessage("正在恢复(复制 + 校验 + 原子替换)…")
        QtWidgets.QApplication.setOverrideCursor(QtCore.Qt.CursorShape.WaitCursor)
        self._worker = _RestoreWorker(Namespace(id=None, num=idx[0], dry_run=False, save=name, snap=snap.name))  # 按目录名, 不靠序号
        self._worker.done.connect(self._restore_done)
        self._worker.finished.connect(self._thread_finished)  # 线程真正结束后才放手, 否则 QThread 可能在运行中被回收
        self._worker.start()

    def _restore_done(self, rc):
        """恢复线程收尾并按结果反馈; 失败时把核心日志摊开给用户看(含回滚结果)"""
        QtWidgets.QApplication.restoreOverrideCursor()
        self.statusBar().clearMessage()
        self._busy = False
        self.refresh()  # 动作启用状态随刷新恢复
        if rc == 0:
            self._notify("若游戏里的存档列表没有刷新, 重启一次游戏", 10000)
            return
        show_failure(self, "恢复备份", "恢复没有完成, 请先不要启动游戏。",
                     "\n".join(_logs[-8:]) or "(没有日志)")


    def _confirm(self, box, ok_text, ok_icon):
        """给 box 装上 [ok_text][取消] 两个按钮并 exec; 只有确实点了前者才返回 True(默认与 Esc 都是取消)"""
        b_ok = box.addButton(ok_text, QtWidgets.QMessageBox.ButtonRole.YesRole)
        b_ok.setIcon(QtGui.QIcon.fromTheme(ok_icon))
        b_cancel = box.addButton("取消", QtWidgets.QMessageBox.ButtonRole.NoRole)
        b_cancel.setIcon(self.style().standardIcon(QtWidgets.QStyle.StandardPixmap.SP_DialogCancelButton))
        box.setDefaultButton(b_cancel)
        box.setEscapeButton(b_cancel)
        box.exec()
        return box.clickedButton() is b_ok

    def do_delete(self):
        snap = self.current_snapshot()
        if snap is None or self._busy:
            return
        name, snap = snap
        g = next((x for x in self.groups if x["name"] == name), None)
        live_now = any(s.name == name for s in bk.honour_saves())  # 实时看盘, 不信 15 秒前的缓存
        valid = [p for p in bk.snapshots_for(name) if (p / "HonourMode.lsv").exists()]  # 杂项目录不算备份
        if not live_now and len(valid) <= 1:
            show_failure(self, "移到回收站",
                         f"这是「{group_label(name, g['char'] if g else '')}」仅存的一份备份, 而且这一局已经没有现场存档——"
                         "删掉它就再也回不来了。不允许删除。")
            return
        box = QtWidgets.QMessageBox(self)
        box.setIcon(QtWidgets.QMessageBox.Icon.Question)
        box.setWindowTitle("移到回收站")
        box.setText(f"把备份 {snap.name} 移到回收站？")  # 可从回收站找回, 不写"无法撤销"
        if not self._confirm(box, "移到回收站", "trash-empty"):
            return
        if not QtCore.QFile.moveToTrash(str(snap)):
            show_failure(self, "移到回收站",
                         f"无法把备份 {snap.name} 移到回收站。备份没有被改动, 请稍后重试。")
            return
        notes = load_notes(name)
        notes.pop(snap.name, None)
        save_notes(name, notes)
        self._notes = notes
        self.refresh()

    def do_verify(self):
        """只读体检全部备份(结构 + 清单), 在工作线程里跑; 结果弹非模态框"""
        if self._busy:
            return
        self._busy = True
        self._update_actions()
        self.statusBar().showMessage("正在校验所有备份…")
        QtWidgets.QApplication.setOverrideCursor(QtCore.Qt.CursorShape.WaitCursor)
        self._worker = _VerifyWorker()
        self._worker.done.connect(self._verify_done)
        self._worker.finished.connect(self._thread_finished)
        self._worker.start()

    def _thread_finished(self):
        self._worker = None  # finished 之后引用才能放手

    def _verify_done(self, text):
        QtWidgets.QApplication.restoreOverrideCursor()
        self.statusBar().clearMessage()
        self._busy = False
        self._update_actions()
        box = QtWidgets.QMessageBox(self)
        box.setWindowTitle("备份体检")
        box.setIcon(QtWidgets.QMessageBox.Icon.Information)
        box.setText(text.strip() or "(没有输出)")
        box.setStandardButtons(QtWidgets.QMessageBox.StandardButton.Ok)
        box.setModal(False)
        box.show()

    def _on_note_changed(self):
        if self._note_loading or self._note_target is None:  # 程序设值、或没有备份可归属, 不算输入
            return
        self._note_dirty = True
        self._note_timer.start()

    def _load_note_text(self, text):
        """由程序设备注框内容: 不算用户输入, 否则每次切行都会把刚加载的备注当成改动再写一遍盘"""
        self._note_loading = True
        try:
            self.d_note.setPlainText(text)
        finally:
            self._note_loading = False

    def _flush_note(self):
        """备注自动保存: 把备注框里的文字写回它所属的备份(_note_target, 与当前选中项无关).
        没改动、没有目标时什么都不做"""
        self._note_timer.stop()
        if not self._note_dirty or self._note_target is None:
            return
        if self._busy:  # 操作进行中不碰备份区; 过一会儿再试
            self._note_timer.start()
            return
        name, sp = self._note_target
        text = self.d_note.toPlainText().strip()
        notes = load_notes(name)
        if text:
            notes[sp.name] = text
        else:
            notes.pop(sp.name, None)
        try:
            save_notes(name, notes)
        except Exception as exc:  # 保持 dirty, 下次输入或切行时再试
            show_failure(self, "保存备注",
                         f"备注没能写入 {name}/_notes.json。文字还在框里, 下次会再试。", repr(exc))
            return
        self._note_dirty = False
        self._notes = notes
        self._notes_by_name[name] = notes
        it = self._find_item((name, sp))
        if it is not None:
            it.setText(COL_NOTE, text)  # 备注列立即反映, 不再弹状态栏消息


def main():
    if os.geteuid() == 0:  # root 会在游戏存档目录与备份区留下 root 属主文件, 游戏和守护都写不了
        QtWidgets.QApplication(sys.argv)
        QtWidgets.QMessageBox.critical(None, "荣誉救星", "不要以 root 运行本程序: 会在游戏存档目录和备份区留下 root 文件。")
        return
    app = QtWidgets.QApplication(sys.argv)
    app.setApplicationName("bg3-honor-savior")
    # Qt 在平台层(xcb 的 _NET_WM_NAME、wayland 的 xdg_toplevel.title)把显示名以 " — <显示名>" 追加到
    # 不以它结尾的标题上(windowHandle().title() 看不到这一步); 两者用同一个名字, 标题栏才只有 "荣誉救星"
    app.setApplicationDisplayName("荣誉救星")
    QtGui.QGuiApplication.setDesktopFileName("bg3-honor-savior")  # 任务栏正确分组
    app.setQuitOnLastWindowClosed(False)  # 关窗收托盘, 退出走托盘菜单
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
