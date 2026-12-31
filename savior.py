#!/usr/bin/env python3
"""BG3 Honour Mode save backup — PySide6 GUI (荣誉救星)

Reuses all the core logic of ~/bin/bg3-honour-backup.py (single source of truth,
one copy of code shared with the CLI/daemon/systemd, changes take effect at once);
the GUI layer only does display and interaction:
  - Backup list grouped by run (party leader name): click a group header to expand/collapse, the newest run expanded by default and the rest collapsed; rows carry the save's own WebP thumbnail, newest first
  - Detail panel: large thumbnail / character / location / md5 consistency / per-backup note (_notes.json)
  - Backup now / restore (with game-running interception and a _replaced recycle-bin safety confirmation) / move to trash / refresh
  - Resident in the tray: closing the window hides it to the tray, quit via the tray menu
  - Auto-refresh when returning to the foreground (tray click, window switch), and every 15 s while shown
  - Fixes a known TUI gap: after a party wipe deletes the save, the backups are still listed and can be restored directly to rebuild it

Run: python3 savior.py   (or chmod +x, then ./savior.py)
Deps: PySide6 (6.12 installed on this system) + Python 3.14+ (stdlib compression.zstd)
Shortcuts: F5 refresh | Ctrl+B backup now | Ctrl+R restore selected | Del move to trash (Ctrl+B / Ctrl+R are primary; the single keys B / R still work)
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

# Follow KDE/Breeze: launched from a terminal or a non-session environment there is
# no platform theme, so request KDE's explicitly (plasma-integration brings:
# Breeze widget style + the system colour scheme/fonts/icons, and follows
#  Plasma theme switches live; setdefault never overrides an existing value, so qt6ct users are unaffected)
os.environ.setdefault("QT_QPA_PLATFORMTHEME", "kde")

REFRESH_MS = 15000  # auto-refresh interval while the window is shown: keeps the list and status bar (game/daemon state) current

COL_WHEN, COL_LEVEL, COL_SIZE, COL_STATE, COL_NOTE = range(5)  # the list's columns; the character name goes in the group header, not repeated per row


# ---------- Reused core (loaded the same way as the TUI) ----------

def _load_module(path, name):
    spec = importutil.spec_from_file_location(name, path)
    mod = importutil.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_HERE = os.path.dirname(os.path.abspath(__file__))
bk = _load_module(os.path.join(_HERE, "bg3-honour-backup.py"), "bk")
bki = _load_module(os.path.join(_HERE, "bg3-save-inspect.py"), "bki")
tr = bk.tr  # shared with the core: one bg3_i18n instance, so set_language reaches both

_logs = []
bk.log = lambda msg: _logs.append(str(msg))  # collect log messages to show in the popups

LEVEL_ZH = {"WLD_Main_A": "荒野", "CTY_Main_A": "下城区"}


def level_zh(level):
    return tr(LEVEL_ZH.get(level or "", level or ""))


# ---------- .lsv parsing (copied from the TUI: md5/character/location, two-layer cache) ----------

_info_cache = {}     # md5 -> (character name, location, Honour Mode off)
_analyze_cache = {}  # Path -> ((mtime_ns, size), (md5, info, mtime))


def _peek(data):
    """Parse .lsv bytes: decompress only meta.lsf + SaveInfo.json. Returns (character, location, Honour Mode off)
    The character name comes from the LeaderName attribute in meta.lsf (works for any script); on a parse failure it falls back to the old "first CJK string" method"""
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
    """Return (md5, (character, location), mtime); a direct cache hit when the file is unchanged, no disk read"""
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


# ---------- Status helpers ----------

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
    """Whether the systemd --user daemon is running (cached 10 s, a failure is not an error)"""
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
    """Readable timestamp: 今天/昨天/前天 HH:MM[:SS], older ones MM月DD日"""
    t = datetime.fromtimestamp(ts)
    now = datetime.now()
    d = (now.date() - t.date()).days
    if d == 0:
        return tr("今天 {0}", f"{t:%H:%M:%S}")
    if d == 1:
        return tr("昨天 {0}", f"{t:%H:%M}")
    if d == 2:
        return tr("前天 {0}", f"{t:%H:%M}")
    if t.year == now.year:
        return t.strftime(tr("%m月%d日 %H:%M"))
    return t.strftime(tr("%Y年%m月%d日"))


def fmt_stamp(name):
    try:
        return datetime.strptime(name, "%Y%m%d-%H%M%S").strftime(tr("%m月%d日 %H:%M:%S"))
    except ValueError:
        return name


def snap_total_mb(snap):
    total = sum(x.stat().st_size for x in snap.rglob("*") if x.is_file())
    return total / 1e6


def _read_json_preserving(path):
    """Read JSON; on a parse failure or a non-object top level the bad file is renamed aside as evidence (with a timestamp) and None returned, never silently treated as empty"""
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
    bk.write_json(notes_path(save_name), notes)  # atomic write: an interruption only leaves a .tmp, never half a JSON


def labels_path():
    return bk.BACKUP_ROOT / "_labels.json"


def load_labels():
    return _read_json_preserving(labels_path()) or {}


def save_labels(labels):
    """Write to disk only when the content changes; the daemon reads it when sending system notifications, replacing save names with party leader names"""
    if labels != load_labels():
        bk.write_json(labels_path(), labels)


def group_label(name, char):
    """Group-header display name: the party leader name; when unavailable (English names etc.) the first 8 chars of the save name"""
    return char or name[:8]

def load_groups():
    """Return (groups, has_save). Each item of groups is a dict(name, char, live, snaps, total_mb, newest),
    newest first by recent activity (live save written or newest snapshot); snaps are also newest first (like the in-game save list).
    The live saves and the backup area are unioned: after a party wipe a run stays listed as long as it has backups, ready to restore and rebuild."""
    saves = {s.name: s for s in bk.honour_saves()}
    names = sorted(set(saves) | set(bk.backup_save_names()))
    try:  # session GUIDs whose Honour Mode is off per the profile; unreadable means empty (other features unaffected)
        disabled = set(bk.profile_disabled_sessions())
    except Exception:
        disabled = set()
    groups, labels = [], load_labels()
    for name in names:
        live = None
        if name in saves:
            f = saves[name] / "HonourMode.lsv"
            try:  # the game may delete the save at any moment (party wipe) or be writing it: unreadable means no live save
                if f.exists():
                    md5, (char, level, honour_off), mtime = analyze(f)
                    live = dict(char=char, level=level, mtime=mtime, honour_off=honour_off,
                                size=f.stat().st_size, md5=md5)
            except OSError:
                live = None
        snaps = list(reversed(bk.snapshots_for(name)))  # newest first
        char = live["char"] if live else ""
        total, newest = 0.0, live["mtime"] if live else 0.0
        snap_off = False  # the flag from the newest snapshot (used to judge when there is no live save)
        for p in snaps:
            try:
                total += snap_total_mb(p)
            except Exception:
                pass
            f = p / "HonourMode.lsv"
            try:  # the snapshot directory may be mid-rotation by the daemon
                if f.exists():
                    md5, (c, _level, h_off), mtime = analyze(f)  # cache hit when the file is unchanged
                    newest = max(newest, mtime)
                    if not char:
                        char = c
                    if not snap_off:
                        snap_off = h_off
            except OSError:
                pass
        # Honour Mode off: said by the live save itself, or the profile's DisabledSingleSaveSessions lists this run
        honour_off = (live["honour_off"] if live else snap_off) or (name.split("__")[0] in disabled)
        groups.append(dict(name=name, char=char, live=live, snaps=snaps, honour_off=honour_off,
                           total_mb=total, newest=newest))
        if char and labels.get(name) != char:
            labels[name] = char
    groups.sort(key=lambda g: g["newest"], reverse=True)
    save_labels(labels)
    return groups, bool(saves)


def steam_cloud_syncing(save_name):
    """Whether Steam is cloud-syncing this run: true if this save name appears in BG3(1086940)'s remotecache.vdf under the user directory"""
    for p in Path.home().glob(".local/share/Steam/userdata/*/1086940/remotecache.vdf"):
        try:
            if save_name in p.read_text(encoding="utf-8", errors="ignore"):
                return True
        except Exception:
            pass
    return False


def thumb_pixmap(snap, w, h, dpr=1.0):
    """The save's own HonourMode.WebP screenshot -> scaled QPixmap; None when there is none.
    dpr is the target screen's ratio: the bitmap is scaled up by dpr and tagged, so it stays sharp on HiDPI screens.
    Results enter QPixmapCache keyed by (file, mtime, size, target size, ratio): auto-refresh rebuilds the whole tree every 15 s,
    and without the cache every 1920x1080 WebP would be re-decoded each time, stalling the main thread for 100-odd ms"""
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
    """Window/tray icon, three-level fallback: the theme's app icon -> icon.png in this directory -> the theme's view-history"""
    icon = QtGui.QIcon.fromTheme("bg3-honor-savior")
    if not icon.isNull():
        return icon
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icon.png")
    if os.path.exists(p):
        return QtGui.QIcon(p)
    return QtGui.QIcon.fromTheme("view-history")


def _settings():
    """KConfig convention: config goes to ~/.config/<app>rc, not Qt's default ~/.config/<app>/<app>.conf"""
    path = os.path.join(
        QtCore.QStandardPaths.writableLocation(
            QtCore.QStandardPaths.StandardLocation.GenericConfigLocation),
        "bg3-honor-saviorrc")
    return QtCore.QSettings(path, QtCore.QSettings.Format.IniFormat)


def show_failure(parent, title, headline, detail=None):
    """Failure dialog: a one-line verdict + expandable raw output (by default the bk logs collected this run)"""
    box = QtWidgets.QMessageBox(parent)
    box.setIcon(QtWidgets.QMessageBox.Icon.Warning)
    box.setWindowTitle(title)
    box.setTextFormat(QtCore.Qt.TextFormat.PlainText)  # angle brackets in paths/logs must not be treated as rich text
    box.setText(headline)
    box.setStandardButtons(QtWidgets.QMessageBox.StandardButton.Ok)
    box.setDetailedText(detail if detail is not None else "\n".join(_logs) or tr("(无输出)"))
    box.exec()


class _RestoreWorker(QtCore.QThread):
    """Run the core's restore in a worker thread (copying a dozen-odd MB + verifying takes seconds) so the main window stays responsive; emits the return code when done"""
    done = QtCore.Signal(int)

    def __init__(self, ns):
        super().__init__()
        self._ns = ns

    def run(self):
        try:
            rc = int(bk.cmd_restore(self._ns))
        except Exception as exc:  # an exception the core didn't catch: record it as a failure; the on-disk state is covered by _journal's startup recovery
            _logs.append(f"恢复线程异常: {exc!r}")
            rc = 1
        self.done.emit(rc)


class _BackupWorker(QtCore.QThread):
    """Run the core's backup-now in a worker thread (waiting for the save to stabilise ≥1.5 s + copying) so the main window doesn't stall; done carries None or (title, detail)"""
    done = QtCore.Signal(object)

    def __init__(self, ns):
        super().__init__()
        self._ns = ns

    def run(self):
        try:
            bk.cmd_backup(self._ns)
            self.done.emit(None)
        except Exception as exc:
            self.done.emit((tr("备份时出错: {0}", exc), traceback.format_exc() + "\n".join(_logs)))


class _VerifyWorker(QtCore.QThread):
    """Run the core's read-only health check (cmd_verify) in a worker thread, collecting stdout into text and emitting it back"""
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
    """Backup list grouped by run: a single click on a group header expands/collapses it (clicks on the expand arrow are handled by QTreeView itself, not toggled again here)"""

    def mousePressEvent(self, event):
        if event.button() != QtCore.Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)  # right/middle clicks only go to QTreeView, no expand toggle
        pos = event.position().toPoint()
        index = self.indexAt(pos)
        super().mousePressEvent(event)  # let QTreeView finish selecting first, then toggle expand
        if index.isValid() and not index.parent().isValid() and pos.x() >= self.indentation():
            item = self.itemAt(pos)
            if item is not None:
                item.setExpanded(not item.isExpanded())


class MainWindow(QtWidgets.QMainWindow):
    def __init__(self):
        super().__init__()
        self._thumb_dpr = self.devicePixelRatioF()
        self.setWindowTitle(tr("荣誉救星"))
        self.setWindowIcon(make_app_icon())
        self.resize(1040, 660)
        geo = _settings().value("window/geometry")
        if isinstance(geo, QtCore.QByteArray):
            self.restoreGeometry(geo)  # keep the default size when restoring fails or the geometry is corrupt
        self.rows = []  # snapshot rows [(save name, snapshot path)] in tree display order
        self.groups = []  # grouped by run, most recent activity first
        self.live_by_name = {}  # save name -> live save info; a run missing from it has been wiped
        self._expanded = {}  # runs the user expanded/collapsed (save name -> bool); untouched ones follow the default
        self._rebuilding = False
        self._busy = False  # restore in progress: no refresh, no window close, no quit, all actions disabled
        self._worker = None
        self._recovery_notes = []
        try:
            self._recovery_notes = bk.recover_journal()  # a restore left unfinished by the last power loss or kill: recover it before anything else
        except Exception as exc:  # a failing recovery must not block GUI startup: this is exactly when it is needed most
            self._recovery_notes = [tr("启动时复原上次未竟的恢复出错: {0!r}。请检查备份区的 _journal/ 目录。", exc)]
        self._has_save = False
        self._notes = {}
        self._note_target = None  # which backup the note box's text belongs to (save name, snapshot path); None for a group header or no selection
        self._note_dirty = False  # the note box holds user input not yet written to disk
        self._note_loading = False  # the value is being set programmatically (loading the note on row switch/refresh), not user input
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

    # ---------- UI construction ----------

    def _build_ui(self):
        # Toolbar (KDE convention: Breeze icons + text; the button style follows the platform theme, no guessing from style names)
        tb = self.addToolBar(tr("主操作"))
        tb.setMovable(False)
        hint = self.style().styleHint(QtWidgets.QStyle.StyleHint.SH_ToolButtonStyle, None, self)
        tb.setToolButtonStyle(QtCore.Qt.ToolButtonStyle(hint))
        self.act_backup = self._act("backup", tr("立即备份"), ("Ctrl+B", "B"), self.do_backup)  # Ctrl is primary, the single key is kept for compatibility
        self.act_restore = self._act("document-revert", tr("恢复…"), ("Ctrl+R", "R"), self.do_restore)  # same as above
        self.act_delete = self._act("trash-empty", tr("移到回收站…"),
                                    QtGui.QKeySequence.StandardKey.Delete, self.do_delete)
        self.act_refresh = self._act("view-refresh", tr("刷新"),
                                     QtGui.QKeySequence.StandardKey.Refresh, self.refresh)
        self._restore_tip = self.act_restore.toolTip()
        for a in (self.act_backup, self.act_restore, self.act_refresh):  # notes save automatically; there is no "保存备注" (save note) action
            tb.addAction(a)
        tb.addSeparator()  # move to trash is the only action that removes content; keep it separated at the end
        tb.addAction(self.act_delete)
        spacer = QtWidgets.QWidget(tb)  # pushes the hamburger button to the far right of the toolbar
        pol = spacer.sizePolicy()
        pol.setHorizontalPolicy(QtWidgets.QSizePolicy.Policy.Expanding)
        spacer.setSizePolicy(pol)
        tb.addWidget(spacer)
        hb = QtWidgets.QToolButton(tb)
        hb.setIcon(QtGui.QIcon.fromTheme("application-menu"))
        hb.setPopupMode(QtWidgets.QToolButton.ToolButtonPopupMode.InstantPopup)
        hb.setToolButtonStyle(QtCore.Qt.ToolButtonStyle.ToolButtonIconOnly)
        hb.setText(tr("菜单"))
        hb.setToolTip(tr("菜单"))  # for screen readers and tooltips; the button itself shows only the icon
        menu = QtWidgets.QMenu(hb)
        self.act_show_sb = menu.addAction(tr("显示状态栏(&A)"))
        self.act_show_sb.setCheckable(True)
        self.act_show_sb.setChecked(True)
        self.act_show_sb.toggled.connect(self.statusBar().setVisible)
        menu.addAction(tr("校验所有备份…")).triggered.connect(self.do_verify)
        menu.addSeparator()
        menu.addAction(tr("关于 荣誉救星")).triggered.connect(lambda: QtWidgets.QMessageBox.about(
            self, tr("关于 荣誉救星"),
            tr("<p><b>荣誉救星</b></p><p>BG3 荣誉模式存档备份工具(PySide6)</p>")))
        hb.setMenu(menu)
        self._hb = hb
        tb.addWidget(hb)
        a_menu = QtGui.QAction(tr("菜单"), self)  # F10 = KStandardShortcut::OpenMainMenu
        a_menu.setShortcut(QtGui.QKeySequence("F10"))
        a_menu.triggered.connect(self._open_menu)
        self.addAction(a_menu)

        # Main body: the run-grouped tree + details (real-column layout); the placeholder page shows when there are no backups at all
        self.split = QtWidgets.QSplitter(QtCore.Qt.Horizontal)
        self.stack = QtWidgets.QStackedWidget()
        self.tree = GroupTree()
        self.tree.setHeaderLabels([tr("时间"), tr("地点"), tr("大小"), tr("状态"), tr("备注")])
        self.tree.setRootIsDecorated(True)
        self.tree.setExpandsOnDoubleClick(False)  # double-click no longer toggles group headers (single click already does)
        self.tree.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.tree.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.tree.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tree.setIconSize(QtCore.QSize(96, 54))
        hdr = self.tree.header()
        hdr.setSectionResizeMode(COL_NOTE, QtWidgets.QHeaderView.ResizeMode.Stretch)  # the note column absorbs the remaining width
        hdr.setSectionsClickable(False)
        # The other four columns are fixed: computed once from the longest strings' font metrics, never re-fitted to content. Adaptive column widths would re-layout on expand/refresh and the UI would look like it is jumping
        fm = self.tree.fontMetrics()
        opt = QtWidgets.QStyleOptionViewItem()
        opt.rect = QtCore.QRect(0, 0, 1000, 60)
        opt.decorationSize = self.tree.iconSize()
        opt.features = QtWidgets.QStyleOptionViewItem.ViewItemFeature.HasDecoration
        opt.text = "x"
        opt.fontMetrics = fm
        # Where backup-row text starts: the root arrow and the child row each take one indent level, plus the thumbnail (96) and its style margins
        text_x = 2 * self.tree.indentation() + self.style().subElementRect(
            QtWidgets.QStyle.SubElement.SE_ItemViewItemText, opt, self.tree).x()
        pad = 2 * (self.style().pixelMetric(QtWidgets.QStyle.PixelMetric.PM_FocusFrameHMargin, None, self.tree) + 1) + 6
        widths = {
            COL_WHEN: text_x + fm.horizontalAdvance(tr("2025年12月30日")) + pad,  # the longest fmt_when format
            COL_LEVEL: fm.horizontalAdvance(tr("下城区")) + pad,  # unregistered levels show their internal name, tail-elided when it doesn't fit; the full name is in the tooltip
            COL_SIZE: fm.horizontalAdvance("15.6 MB") + pad,
            COL_STATE: max(fm.horizontalAdvance(tr("现场存档 今天 23:59:59")),  # the two longest group-header state strings
                           fm.horizontalAdvance(tr("无现场存档, 可恢复重建"))) + pad,
        }
        for col, wdt in widths.items():
            hdr.setSectionResizeMode(col, QtWidgets.QHeaderView.ResizeMode.Fixed)
            hdr.resizeSection(col, wdt)
        # The note column (Stretch) bottoms out at 100 when space runs out; the tree's minimum width is sized for that, otherwise a horizontal scrollbar appears
        self.tree.setMinimumWidth(sum(widths.values()) + 100 + 16)
        self.tree.setAlternatingRowColors(True)
        self.tree.setWordWrap(False)
        self.tree.setAnimated(True)  # expand/collapse has a height transition, not an instant jump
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
        self.ph_title = QtWidgets.QLabel(tr("还没有备份"))
        f = self.ph_title.font()
        f.setPointSizeF(f.pointSizeF() * 1.35)
        f.setWeight(QtGui.QFont.Weight.DemiBold)
        self.ph_title.setFont(f)
        self.ph_title.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        pv.addWidget(self.ph_title)
        self.ph_text = QtWidgets.QLabel()
        self.ph_text.setWordWrap(True)  # without wrapping the minimum width equals the full text width, and the left column can't be narrowed
        self.ph_text.setAlignment(QtCore.Qt.AlignmentFlag.AlignHCenter)
        # Cap the blurb at ~30 character widths (computed from font metrics, no hard-coded pixels); wrap beyond that
        self.ph_text.setMaximumWidth(30 * QtGui.QFontMetrics(self.ph_text.font()).horizontalAdvance("M"))
        text_row = QtWidgets.QHBoxLayout()  # stretch on both sides -> centered. Don't pass an alignment flag to addWidget:
        text_row.addStretch(1)              # items with alignment get no heightForWidth height from the layout, and wrapped text gets clipped
        text_row.addWidget(self.ph_text)
        text_row.addStretch(1)
        pv.addLayout(text_row)
        pv.addItem(QtWidgets.QSpacerItem(  # one line of separation between the blurb and the button, larger than the line spacing
            0, QtGui.QFontMetrics(self.ph_text.font()).lineSpacing(),
            QtWidgets.QSizePolicy.Policy.Minimum, QtWidgets.QSizePolicy.Policy.Minimum))
        self.ph_btn = QtWidgets.QPushButton()
        self.ph_btn.clicked.connect(self._placeholder_action)
        btn_row = QtWidgets.QHBoxLayout()  # stretch on both sides: the button keeps its natural width and stays centered instead of spanning the column
        btn_row.addStretch(1)
        btn_row.addWidget(self.ph_btn)
        btn_row.addStretch(1)
        pv.addLayout(btn_row)
        pv.addStretch(1)
        self.stack.addWidget(ph)
        self.split.addWidget(self.stack)

        detail = QtWidgets.QWidget()
        dv = QtWidgets.QVBoxLayout(detail)
        self.d_thumb = QtWidgets.QLabel(tr("(无截图)"))
        self.d_thumb.setAlignment(QtCore.Qt.AlignCenter)
        self.d_thumb.setMinimumSize(320, 180)
        dv.addWidget(self.d_thumb)
        # Details: a label-value form (KDE convention, not words glued with connectors); spacing left to the style's defaults
        self.d_vals = {}
        form = QtWidgets.QFormLayout()
        # The value column takes the whole column width (Breeze by default grants only sizeHint width; a wrapping value label would be clipped to one line's height)
        form.setFieldGrowthPolicy(QtWidgets.QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        for key in ("时间", "角色", "地点", "大小", "状态", "编号"):
            v = QtWidgets.QLabel("—")
            v.setWordWrap(True)
            self.d_vals[key] = v
            form.addRow(tr(key) + ":", v)
        self.d_live = QtWidgets.QLabel("—")  # the live save belongs to no single backup; it gets its own row
        self.d_live.setWordWrap(True)
        form.addRow(tr("现场存档:"), self.d_live)
        dv.addLayout(form)
        self.d_path = QtWidgets.QLabel("")
        self.d_path.setWordWrap(True)
        self.d_path.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        self.d_path.setFont(QtGui.QFontDatabase.systemFont(
            QtGui.QFontDatabase.SystemFont.SmallestReadableFont))
        dv.addWidget(self.d_path)
        dv.addWidget(QtWidgets.QLabel(tr("备注:")))
        self.d_note = QtWidgets.QPlainTextEdit()
        self.d_note.setPlaceholderText(tr("给这个备份留一句话, 停下就自动保存(如: 打最终战前 / 拿到铭盾后)"))
        self._note_timer = QtCore.QTimer(self)  # auto-save shortly after typing stops; selection switch/refresh/window close saves immediately via _flush_note
        self._note_timer.setSingleShot(True)
        self._note_timer.setInterval(800)
        self._note_timer.timeout.connect(self._flush_note)
        self.d_note.textChanged.connect(self._on_note_changed)
        # Visible height = 3 lines + frame + document margin (undercounting documentMargin clips the 3rd line's bottom edge)
        self.d_note.setMaximumHeight(
            3 * QtGui.QFontMetrics(self.d_note.font()).lineSpacing()
            + 2 * (self.d_note.frameWidth() + self.d_note.document().documentMargin()))
        dv.addWidget(self.d_note)
        dv.addStretch(1)
        detail_scroll = QtWidgets.QScrollArea()  # overflow goes to a scrollbar; no widgets stacked onto each other
        detail_scroll.setWidgetResizable(True)
        detail_scroll.setWidget(detail)
        detail_scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.split.addWidget(detail_scroll)
        self.split.setStretchFactor(0, 1)
        self.split.setStretchFactor(1, 1)
        self.split.setSizes([660, 380])  # the list must fit the fixed columns + the note column; 380 is enough for the detail panel's enlarged screenshot
        st = _settings().value("window/splitter")
        if isinstance(st, QtCore.QByteArray):
            self.split.restoreState(st)  # keep the defaults above when restoring fails
        self.setCentralWidget(self.split)  # the list/details sit flush against the toolbar and status bar

        # Status bar: the left side is for transient messages, permanent widgets sit at the right end (icons dialog-ok/dialog-warning: a grey check/an orange triangle;
        # state-ok/state-warning in the theme are cloud-shaped and look like sync status)
        sb = self.statusBar()
        self.s_save, self.s_save_i, self.s_save_t = self._status_item("dialog-warning")
        self.s_game, self.s_game_i, self.s_game_t = self._status_item("dialog-ok")
        self.s_daemon, self.s_daemon_i, self.s_daemon_t = self._status_item("dialog-ok")
        self.s_count = QtWidgets.QLabel()
        for w in (self.s_save, self.s_game, self.s_daemon, self.s_count):
            sb.addPermanentWidget(w)

    def _act(self, icon_name, text, shortcut, slot):
        """Create an action: theme icon + label + shortcut; the tooltip is 'label (shortcut)'.
        shortcut may be None / a string / a sequence like (primary shortcut, compatibility single key) / a QKeySequence.StandardKey"""
        a = QtGui.QAction(QtGui.QIcon.fromTheme(icon_name), text, self)
        if isinstance(shortcut, QtGui.QKeySequence.StandardKey):
            keys = QtGui.QKeySequence.keyBindings(shortcut)
        elif shortcut is not None:
            keys = [QtGui.QKeySequence(k) for k in (shortcut if isinstance(shortcut, (tuple, list)) else (shortcut,))]  # sequence: the single key is kept for compatibility, the first goes into the tooltip
        else:
            keys = []
        if keys:
            a.setShortcuts(keys)
        key = a.shortcut().toString(QtGui.QKeySequence.SequenceFormat.NativeText)
        a.setToolTip(f"{text} ({key})" if key else text)
        a.triggered.connect(slot)
        return a

    def _status_item(self, icon_name):
        """A status-bar permanent widget: 16px theme icon + text; returns (widget, icon, text)"""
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
        self.tray.setToolTip(tr("荣誉救星"))
        menu = QtWidgets.QMenu(self)  # given a parent so it isn't garbage-collected
        a_show = QtGui.QAction(QtGui.QIcon.fromTheme("window-restore"), tr("显示主窗口"), menu)
        a_quit = QtGui.QAction(QtGui.QIcon.fromTheme("application-exit"), tr("退出(&Q)"), self)
        # Standard keys can come back empty in environments without a platform theme; setShortcuts([]) silently drops the shortcut, hence the fallback
        a_quit.setShortcuts(QtGui.QKeySequence.keyBindings(QtGui.QKeySequence.StandardKey.Quit)
                            or [QtGui.QKeySequence("Ctrl+Q")])
        a_quit.setToolTip(f"{tr('退出')} ({a_quit.shortcut().toString(QtGui.QKeySequence.SequenceFormat.NativeText)})")  # not a_quit.text(): it carries the (&Q) mnemonic
        a_show.triggered.connect(self._show_window)
        a_quit.triggered.connect(self._quit)
        menu.addAction(a_show)
        menu.addAction(self.act_backup)  # reuse the toolbar action: same icon/shortcut/disabled state
        menu.addSeparator()
        self.addAction(a_quit)  # the shortcut only fires when attached in the main-window context; attached only to an unshown menu it does nothing
        menu.addAction(a_quit)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._tray_activated)
        self.tray.show()

    def _tray_activated(self, reason):
        # Plasma's left click sends Trigger then Trigger again (not DoubleClick); accept both
        if reason in (QtWidgets.QSystemTrayIcon.ActivationReason.Trigger,
                      QtWidgets.QSystemTrayIcon.ActivationReason.DoubleClick):
            self._show_window()

    def _quit(self):
        if self._busy:
            self._notify(tr("操作正在进行, 完成后再退出"))
            return
        self._flush_note()
        QtWidgets.QApplication.instance().quit()

    def _show_window(self):
        self.show()
        self.raise_()
        self.activateWindow()
        self._auto_refresh()  # when the window is already visible (minimised/obscured), show() fires no showEvent

    def _auto_refresh(self):
        """Refresh when shown and no modal dialog is open; during an operation the event loop is blocked, the timer can't slip in"""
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
        if not self._busy:  # no tree rebuild while an operation runs (even read-only would be pointless and would interrupt the state)
            self.refresh()  # the first refresh happens before the window is shown, and the real device ratio is only known once shown; coming back from the tray also needs fresh data
        if self._recovery_notes:  # a previously unfinished restore was recovered at startup; tell the user
            notes, self._recovery_notes = self._recovery_notes, []
            box = QtWidgets.QMessageBox(self)
            box.setWindowTitle(tr("上次未完成的恢复已处理"))
            box.setIcon(QtWidgets.QMessageBox.Icon.Information)
            box.setText("\n".join(notes))
            box.setStandardButtons(QtWidgets.QMessageBox.StandardButton.Ok)
            box.setModal(False)
            box.show()

    def event(self, e):
        if e.type() == QtCore.QEvent.Type.DevicePixelRatioChange:
            QtCore.QTimer.singleShot(0, lambda: not self._busy and self.refresh())  # repaint the whole tree after dragging to a screen with a different ratio; deferred to avoid re-entrancy
        elif e.type() == QtCore.QEvent.Type.WindowActivate:
            self._auto_refresh()  # switching back to the window refreshes; no F5 needed
        return super().event(e)

    def closeEvent(self, event):
        if self._busy:
            self._notify(tr("操作正在进行, 完成后再关窗口"))
            event.ignore()
            return
        self._flush_note()
        self._save_state()  # closing into the tray bypasses aboutToQuit, so the geometry must be saved here
        if self.tray is not None and self.tray.isVisible():
            self.hide()
            event.ignore()
        else:
            event.accept()

    # ---------- Data and display ----------

    def refresh(self, select_newest=None):
        """Rebuild the tree. select_newest: True selects the newest run's newest snapshot, a save name selects that run's newest, None re-finds the previous selection by identity"""
        self._flush_note()  # the rebuild clears the tree; flush the note being typed to disk first (it stays in the box and is preserved below by identity)
        self._thumb_dpr = self.devicePixelRatioF()
        old_snap, old_group = self.current_snapshot(), self.current_group()  # the identity of the selection before the refresh, not the row number
        self.groups, self._has_save = load_groups()
        self.live_by_name = {g["name"]: g["live"] for g in self.groups if g["live"]}
        tree = self.tree
        tree.setUpdatesEnabled(False)
        tree.blockSignals(True)  # currentItemChanged during the rebuild must not reach _on_select, or it would wipe the note being typed
        self._rebuilding = True  # expand/collapse set programmatically during the rebuild is not recorded as a user preference
        try:
            self._rebuild(select_newest, old_snap, old_group)
        except Exception as exc:
            self._notify(tr("刷新出错: {0!r}; 下次自动刷新会重试", exc))
        finally:
            tree.blockSignals(False)
            self._rebuilding = False
            tree.setUpdatesEnabled(True)
        # Re-selecting the same item emits no selection signal, so the details are refreshed unconditionally here; the note box is kept only when the selection is still the pre-refresh item
        keep_note = old_snap is not None and self.current_snapshot() == old_snap
        self._on_select(keep_note=keep_note)
        self._refresh_status()
        if self._has_save:
            self.ph_text.setText(tr("点击“立即备份”保存当前的荣誉模式存档。"))
            self.ph_btn.setText(tr("立即备份"))
            self.ph_btn.setIcon(QtGui.QIcon.fromTheme("backup"))
        else:
            self.ph_text.setText(tr("未找到荣誉模式存档。启动游戏并开始荣誉模式后，点“刷新”重新检测。"))
            self.ph_btn.setText(tr("刷新"))
            self.ph_btn.setIcon(QtGui.QIcon.fromTheme("view-refresh"))
        self.stack.setCurrentIndex(0 if self.rows else 1)

    def _rebuild(self, select_newest, old_snap, old_group):
        """The body of refresh: clear and rebuild the tree; refresh handles signal blocking, the exception fallback and state reset"""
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
            head.setText(COL_LEVEL, tr("{0} 份", len(g['snaps'])))
            head.setText(COL_SIZE, f"{g['total_mb']:.0f} MB")
            state = tr("现场存档 {0}", fmt_when(g['live']['mtime'])) if g["live"] else (
                tr("无现场存档, 可恢复重建") if g["snaps"] else tr("无现场存档, 也无备份"))
            head.setText(COL_STATE, state)
            if g["honour_off"]:  # the state column's width is fixed; the warning goes in the group header's otherwise-empty note column so it shows in full
                head.setText(COL_NOTE, tr("⚠ 荣誉模式已关闭"))
            head.setData(COL_WHEN, QtCore.Qt.ItemDataRole.UserRole, ("group", g["name"]))
            if g["snaps"]:  # the group header uses the run's newest screenshot as its small icon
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
                    when = tr("{0} (缺少 .lsv)", fmt_stamp(snap.name))
                try:
                    mb = snap_total_mb(snap)
                except Exception:
                    mb = 0.0
                is_cur = md5 is not None and md5 == live_md5
                it.setText(COL_WHEN, when)
                it.setText(COL_LEVEL, level_zh(level) or "—")
                it.setToolTip(COL_LEVEL, level or "")  # fixed column width; an unregistered level's internal name may be elided, the full name goes in the tooltip
                it.setText(COL_SIZE, f"{mb:.1f} MB")
                it.setText(COL_STATE, tr("当前存档") if is_cur else (tr("荣誉已关闭") if honour_off else "—"))
                it.setText(COL_NOTE, notes.get(snap.name, ""))
                it.setTextAlignment(COL_SIZE, QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter)
                pm = thumb_pixmap(snap, 96, 54, self._thumb_dpr)
                if pm is not None:
                    it.setIcon(COL_WHEN, QtGui.QIcon(pm))
                it.setData(COL_WHEN, QtCore.Qt.ItemDataRole.UserRole, ("snap", g["name"], snap))
                self.rows.append((g["name"], snap))
            # Runs the user hasn't touched follow the default: the newest run expanded, the rest collapsed; touched ones keep the user's choice
            head.setExpanded(self._expanded.get(g["name"], g is self.groups[0]))
        target = None
        if self.rows:
            newest = self.groups[0]
            if isinstance(select_newest, str):  # the run just backed up: select its newest snapshot
                head = self._find_item((select_newest, None))
                target = head.child(0) if head is not None and head.childCount() else None
            elif select_newest:
                target = self._find_item((newest["name"], newest["snaps"][0])) if newest["snaps"] else None
            if target is None and old_snap is not None:
                target = self._find_item(old_snap)
            if target is None and old_group is not None:
                target = self._find_item((old_group, None))
            if target is None:  # the pre-refresh selection is gone (e.g. moved to the recycle bin): fall back to the newest run's newest snapshot
                target = self._find_item((newest["name"], newest["snaps"][0])) if newest["snaps"] else None
        if target is not None:
            tree.setCurrentItem(target)
            parent = target.parent()
            if parent is not None:
                # setCurrentItem auto-expands the parent group: restore per the user's remembered preference; don't expand a group the user collapsed just to reveal the selection
                parent.setExpanded(self._expanded.get(
                    parent.data(COL_WHEN, QtCore.Qt.ItemDataRole.UserRole)[1], parent.isExpanded()))
            if parent is None or parent.isExpanded():
                tree.scrollToItem(target)
    def _find_item(self, key):
        """Find a tree item by identity: (save name, snapshot path) finds a snapshot row, (save name, None) finds the group header; returns None when not found"""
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
        """Status-bar permanent widgets; the count uses the values accumulated in this refresh() loop"""
        run = game_running_cached()
        daemon = daemon_active()
        self.s_game_i.setPixmap(QtGui.QIcon.fromTheme(
            "dialog-warning" if run else "dialog-ok").pixmap(QtCore.QSize(16, 16)))
        self.s_game_t.setText(tr("游戏运行中, 无法恢复") if run else tr("游戏未运行"))
        self.s_daemon_i.setPixmap(QtGui.QIcon.fromTheme(
            "dialog-ok" if daemon else "dialog-warning").pixmap(QtCore.QSize(16, 16)))
        self.s_daemon_t.setText(tr("守护运行中") if daemon else tr("守护未运行"))
        self.s_daemon.setToolTip("" if daemon else "systemctl --user start bg3-honour-backup")
        self.s_count.setText(tr("备份: {0} 份, 共 {1:.0f} MB (上限 {2} 份/局)", len(self.rows), self._total_mb, bk.KEEP))
        self.s_save.setVisible(not self._has_save)
        # With no backups it no longer says "可从备份恢复" (restorable from backups), matching the placeholder page's wording
        self.s_save_t.setText(tr("未找到游戏存档, 可从备份恢复") if self.rows else tr("未找到游戏存档"))


    def current_group(self):
        """The run (save name) the current item belongs to; returns None with no selection"""
        it = self.tree.currentItem()
        while it is not None and it.parent() is not None:
            it = it.parent()
        data = it.data(COL_WHEN, QtCore.Qt.ItemDataRole.UserRole) if it is not None else None
        return data[1] if data else None

    def current_snapshot(self):
        """The selected snapshot row (save name, snapshot path); returns None when a group header or nothing is selected"""
        it = self.tree.currentItem()
        data = it.data(COL_WHEN, QtCore.Qt.ItemDataRole.UserRole) if it is not None else None
        return (data[1], data[2]) if data and data[0] == "snap" else None

    def _record_expanded(self, item, expanded):
        """Remember the user's expand/collapse for a run; reused when auto-refresh rebuilds"""
        if self._rebuilding:
            return
        data = item.data(COL_WHEN, QtCore.Qt.ItemDataRole.UserRole)
        if data and data[0] == "group":
            self._expanded[data[1]] = expanded

    def _on_double_click(self, item, _column):
        if item.parent() is not None:  # group headers already toggle on single click; double-click does nothing more for them
            self.do_restore()


    def _update_actions(self):
        if self._busy:  # restore in progress: all actions disabled to avoid concurrent touches of the backup area
            for a in (self.act_backup, self.act_restore, self.act_delete, self.act_refresh):
                a.setEnabled(False)
            return
        """Enable actions per the current item: a snapshot row can restore/move to trash; a group header can only back up that run; with no selection restore and friends stay disabled"""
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
        self.act_restore.setToolTip(tr("游戏运行中, 无法恢复; 请先退出游戏") if (snap is not None and run) else self._restore_tip)


    def _on_select(self, keep_note=False):
        if not keep_note:  # switching to another item: write the note being typed back to its original snapshot first; never drop it silently
            self._flush_note()
        self._update_actions()  # with no selection the code below returns early, hence this comes first
        snap, group = self.current_snapshot(), self.current_group()
        g = next((x for x in self.groups if x["name"] == group), None)
        if g is None:
            self.d_thumb.clear()
            self.d_thumb.setText(tr("(无截图)"))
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
                                + (tr("  ⚠ 荣誉模式已关闭(存档标记)") if live['honour_off'] else ""))
        else:
            self.d_live.setText(tr("未找到这一局的现场存档(团灭或手动删除), 可从下面的备份重建"))
        if g["honour_off"]:
            self.d_live.setToolTip(tr("这一局的荣誉模式已被关闭: 存档内 DisabledSingleSave 为真, 或档案 profile8.lsf 的\n"
                                      "DisabledSingleSaveSessions 列了它. 恢复团灭前的快照可还原存档侧标记; 档案侧标记需另行处理."))
        else:
            self.d_live.setToolTip("")
        self.d_note.setEnabled(snap is not None)
        if snap is None:  # group header: a summary of the run
            newest = g["snaps"][0] if g["snaps"] else None
            pm = thumb_pixmap(newest, 400, 225, self._thumb_dpr) if newest else None
            if pm is not None:
                self.d_thumb.setPixmap(pm)
            else:
                self.d_thumb.clear()
                self.d_thumb.setText(tr("(该局没有备份)"))
            f = newest / "HonourMode.lsv" if newest else None
            self.d_vals["时间"].setText(fmt_when(analyze(f)[2]) if f is not None and f.exists() else "—")
            self.d_vals["角色"].setText(group_label(g["name"], g["char"]))
            self.d_vals["地点"].setText((level_zh(live["level"]) or "—") if live else "—")
            self.d_vals["大小"].setText(f"{g['total_mb']:.0f} MB")
            self.d_vals["状态"].setText(tr("有现场存档") if live else tr("无现场存档"))
            self.d_vals["编号"].setText(tr("{0} 份", len(g['snaps'])))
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
            when = tr("{0} (缺少 .lsv)", fmt_stamp(sp.name))
            is_cur = False
        pm = thumb_pixmap(sp, 400, 225, self._thumb_dpr)
        if pm is not None:
            self.d_thumb.setPixmap(pm)
        else:
            self.d_thumb.clear()
            self.d_thumb.setText(tr("(该备份无 WebP 截图)"))
        self.d_vals["时间"].setText(when)
        self.d_vals["角色"].setText(char or "—")
        self.d_vals["地点"].setText(level_zh(level) or "—")
        self.d_vals["大小"].setText(f"{snap_total_mb(sp):.1f} MB")
        self.d_vals["状态"].setText((tr("当前存档内容") if is_cur else "—") + (tr("  ⚠ 荣誉模式已关闭") if honour_off else ""))
        self.d_vals["编号"].setText(f"{g['snaps'].index(sp) + 1} / {len(g['snaps'])}")
        self.d_path.setText(str(sp))
        self._note_target = snap
        if not keep_note:
            self._notes = self._notes_by_name.get(name) or load_notes(name)
            self._load_note_text(self._notes.get(sp.name, ""))


    def _notify(self, text, msec=5000):
        """Transient hint: a status-bar message when the status bar is visible, otherwise a reused non-modal message box"""
        sb = self.statusBar()
        if not sb.isHidden():
            sb.showMessage(text, msec)
            return
        if self._tip_box is None:
            self._tip_box = QtWidgets.QMessageBox(self)
            self._tip_box.setModal(False)  # the default is modal; left unchanged, the main window's shortcuts stop working after show()
            self._tip_box.setIcon(QtWidgets.QMessageBox.Icon.Information)
            self._tip_box.setWindowTitle(tr("荣誉救星"))
            self._tip_box.setTextFormat(QtCore.Qt.TextFormat.PlainText)
            self._tip_box.setStandardButtons(QtWidgets.QMessageBox.StandardButton.Ok)
        self._tip_box.setText(text)
        self._tip_box.show()
        self._tip_box.raise_()

    # ---------- Actions ----------

    def do_backup(self):
        if self._busy:
            return
        _logs.clear()
        scope = self.current_snapshot() or self.current_group()  # with a snapshot row/group header selected, back up only that run; with nothing selected, back up everything
        scope = scope[0] if isinstance(scope, tuple) else scope
        if scope is not None and scope not in self.live_by_name:
            show_failure(self, tr("立即备份"), tr("这一局没有现场存档(团灭或手动删除), 没有可备份的内容。"))
            return
        if not bk.honour_saves():
            show_failure(self, tr("立即备份"), tr("没有找到荣誉模式存档, 没有可备份的内容。"))
            return
        self._backup_ctx = (scope, {p for s in bk.honour_saves() for p in bk.snapshots_for(s.name)})
        self._busy = True
        self._update_actions()
        self.statusBar().showMessage(tr("正在备份(等待存档稳定)…"))
        QtWidgets.QApplication.setOverrideCursor(QtCore.Qt.CursorShape.WaitCursor)
        self._worker = _BackupWorker(Namespace(save=scope))
        self._worker.done.connect(self._backup_done)
        self._worker.finished.connect(self._thread_finished)
        self._worker.start()

    def _backup_done(self, error):
        """Backup-thread wrap-up: error is None or (title, detail)"""
        QtWidgets.QApplication.restoreOverrideCursor()
        self.statusBar().clearMessage()
        self._busy = False
        if error is not None:
            show_failure(self, tr("立即备份"), *error)
            return
        scope, before = self._backup_ctx
        self.refresh(select_newest=scope or True)
        # cmd_backup's return code is unreliable (still 0 when a snapshot is abandoned after a timeout); judge success by the before/after diff of snapshot directories
        if {p for _, p in self.rows} - before:
            return  # the new row appearing and getting selected is feedback enough; no dialog
        if any("内容" in m for m in _logs):
            self._notify(tr("存档内容与最近一份备份相同, 未重复创建"))
            return
        if any("跳过" in m for m in _logs):
            self._notify(tr("刚刚已生成过同一秒的备份, 未重复创建"))
            return
        if any("持续写入超时" in m for m in _logs):
            show_failure(self, tr("立即备份"),
                         tr("没有生成新的备份。存档持续写入超过 30 秒, 等游戏保存结束后再试一次。"))
        else:
            show_failure(self, tr("立即备份"),
                         tr("没有生成新的备份。") + (_logs[-1] if _logs else ""))

    def do_restore(self):
        snap = self.current_snapshot()
        if snap is None or self._busy:
            return
        name, snap = snap
        if game_running_cached():
            self._notify(tr("游戏运行中, 无法恢复; 请先退出游戏"))
            return
        idx = [k for k, p in enumerate(bk.snapshots_for(name), 1) if p == snap]
        if not idx:
            show_failure(self, tr("恢复备份"), tr("备份索引异常, 请刷新后重试"))
            return
        box = QtWidgets.QMessageBox(self)
        box.setIcon(QtWidgets.QMessageBox.Icon.Warning)  # about to overwrite the live save
        box.setWindowTitle(tr("恢复备份"))
        box.setText(tr("恢复备份 {0}？", snap.name))
        lines = [tr("当前存档会先原子地换进 _replaced 回收站(任何时刻目录都是完整的), 恢复后逐文件校验, 失败自动回滚。")
                 if name in self.live_by_name else
                 tr("现场没有这一局的荣誉存档, 会用这份备份重建存档文件夹, 恢复后逐文件校验。")]
        if steam_cloud_syncing(name):
            lines.append(tr("Steam Cloud 在追踪这局存档: 恢复后下次启动游戏会上传, 若 Steam 弹出冲突对话框请选择本地文件; 团灭后恢复建议先离线进游戏做一次新保存再联网。"))
        box.setInformativeText(" ".join(lines))
        if not self._confirm(box, tr("恢复"), "document-revert"):
            return
        _logs.clear()
        self._busy = True
        self._update_actions()
        self.statusBar().showMessage(tr("正在恢复(复制 + 校验 + 原子替换)…"))
        QtWidgets.QApplication.setOverrideCursor(QtCore.Qt.CursorShape.WaitCursor)
        self._worker = _RestoreWorker(Namespace(id=None, num=idx[0], dry_run=False, save=name, snap=snap.name))  # by directory name, not by index
        self._worker.done.connect(self._restore_done)
        self._worker.finished.connect(self._thread_finished)  # release the reference only after the thread has really finished, otherwise the QThread may be garbage-collected mid-run
        self._worker.start()

    def _restore_done(self, rc):
        """Restore-thread wrap-up with result feedback; on failure the core logs are laid out for the user (including the rollback result)"""
        QtWidgets.QApplication.restoreOverrideCursor()
        self.statusBar().clearMessage()
        self._busy = False
        self.refresh()  # action enablement is restored along with the refresh
        if rc == 0:
            self._notify(tr("若游戏里的存档列表没有刷新, 重启一次游戏"), 10000)
            return
        show_failure(self, tr("恢复备份"), tr("恢复没有完成, 请先不要启动游戏。"),
                     "\n".join(_logs[-8:]) or tr("(没有日志)"))


    def _confirm(self, box, ok_text, ok_icon):
        """Fit box with the two buttons [ok_text][取消] and exec it; returns True only when the former was really clicked (both the default and Esc cancel)"""
        b_ok = box.addButton(ok_text, QtWidgets.QMessageBox.ButtonRole.YesRole)
        b_ok.setIcon(QtGui.QIcon.fromTheme(ok_icon))
        b_cancel = box.addButton(tr("取消"), QtWidgets.QMessageBox.ButtonRole.NoRole)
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
        live_now = any(s.name == name for s in bk.honour_saves())  # look at the disk live; don't trust a 15-second-old cache
        valid = [p for p in bk.snapshots_for(name) if (p / "HonourMode.lsv").exists()]  # junk directories don't count as backups
        if not live_now and len(valid) <= 1:
            show_failure(self, tr("移到回收站"),
                         tr("这是「{0}」仅存的一份备份, 而且这一局已经没有现场存档——"
                            "删掉它就再也回不来了。不允许删除。", group_label(name, g['char'] if g else '')))
            return
        box = QtWidgets.QMessageBox(self)
        box.setIcon(QtWidgets.QMessageBox.Icon.Question)
        box.setWindowTitle(tr("移到回收站"))
        box.setText(tr("把备份 {0} 移到回收站？", snap.name))  # recoverable from the recycle bin, so it doesn't say "无法撤销" (cannot be undone)
        if not self._confirm(box, tr("移到回收站"), "trash-empty"):
            return
        if not QtCore.QFile.moveToTrash(str(snap)):
            show_failure(self, tr("移到回收站"),
                         tr("无法把备份 {0} 移到回收站。备份没有被改动, 请稍后重试。", snap.name))
            return
        notes = load_notes(name)
        notes.pop(snap.name, None)
        save_notes(name, notes)
        self._notes = notes
        self.refresh()

    def do_verify(self):
        """Read-only health check of all backups (structure + manifest), run in a worker thread; the result pops up in a non-modal box"""
        if self._busy:
            return
        self._busy = True
        self._update_actions()
        self.statusBar().showMessage(tr("正在校验所有备份…"))
        QtWidgets.QApplication.setOverrideCursor(QtCore.Qt.CursorShape.WaitCursor)
        self._worker = _VerifyWorker()
        self._worker.done.connect(self._verify_done)
        self._worker.finished.connect(self._thread_finished)
        self._worker.start()

    def _thread_finished(self):
        self._worker = None  # only after finished may the reference be released

    def _verify_done(self, text):
        QtWidgets.QApplication.restoreOverrideCursor()
        self.statusBar().clearMessage()
        self._busy = False
        self._update_actions()
        box = QtWidgets.QMessageBox(self)
        box.setWindowTitle(tr("备份体检"))
        box.setIcon(QtWidgets.QMessageBox.Icon.Information)
        box.setText(text.strip() or tr("(没有输出)"))
        box.setStandardButtons(QtWidgets.QMessageBox.StandardButton.Ok)
        box.setModal(False)
        box.show()

    def _on_note_changed(self):
        if self._note_loading or self._note_target is None:  # a programmatic assignment, or no backup to attribute it to, is not input
            return
        self._note_dirty = True
        self._note_timer.start()

    def _load_note_text(self, text):
        """Set the note box content programmatically: not user input, otherwise every row switch would treat the just-loaded note as a change and write it to disk again"""
        self._note_loading = True
        try:
            self.d_note.setPlainText(text)
        finally:
            self._note_loading = False

    def _flush_note(self):
        """Note auto-save: write the note box's text back to the backup it belongs to (_note_target, regardless of the current selection).
        Does nothing when there is no change or no target"""
        self._note_timer.stop()
        if not self._note_dirty or self._note_target is None:
            return
        if self._busy:  # don't touch the backup area while an operation runs; retry shortly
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
        except Exception as exc:  # stay dirty; retry on the next input or row switch
            show_failure(self, tr("保存备注"),
                         tr("备注没能写入 {0}/_notes.json。文字还在框里, 下次会再试。", name), repr(exc))
            return
        self._note_dirty = False
        self._notes = notes
        self._notes_by_name[name] = notes
        it = self._find_item((name, sp))
        if it is not None:
            it.setText(COL_NOTE, text)  # the note column reflects it immediately; no extra status-bar message


def main():
    if os.geteuid() == 0:  # root would leave root-owned files in the game save directory and the backup area, which neither the game nor the daemon can write
        QtWidgets.QApplication(sys.argv)
        QtWidgets.QMessageBox.critical(None, tr("荣誉救星"), tr("不要以 root 运行本程序: 会在游戏存档目录和备份区留下 root 文件。"))
        return
    app = QtWidgets.QApplication(sys.argv)
    app.setApplicationName("bg3-honor-savior")
    # At the platform layer (xcb's _NET_WM_NAME, wayland's xdg_toplevel.title) Qt appends the display name as " — <display name>"
    # to titles not already ending with it (windowHandle().title() doesn't show this step); both use the same name so the title bar reads only "荣誉救星"
    app.setApplicationDisplayName(tr("荣誉救星"))
    QtGui.QGuiApplication.setDesktopFileName("bg3-honor-savior")  # correct taskbar grouping
    app.setQuitOnLastWindowClosed(False)  # closing the window hides to the tray; quitting goes through the tray menu
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
