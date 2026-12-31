#!/usr/bin/env python3
"""Safety/interaction tests for the GUI layer (offscreen, temp directories, never touching the real backup area; XDG_CONFIG_HOME redirected, no real rc written).

Run: python3 -m unittest tests/test_gui.py -v
Coverage: the busy-guard matrix, a note being typed surviving refresh, user-collapsed groups staying collapsed after refresh, the delete guard re-checking live (not trusting the cache; junk directories do not count as backups),
non-dict JSON not crashing startup and preserving evidence, state reset after an exception mid-refresh, a startup recovery error not blocking the GUI, worker-thread lifetime stress (subprocess, 30 restores).
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["QT_QPA_PLATFORMTHEME"] = ""  # offscreen + the kde platform theme combo segfaults
os.environ["XDG_CONFIG_HOME"] = tempfile.mkdtemp(prefix="bk-xdg-")
os.environ.setdefault("BG3_LANG", "zh")  # this suite asserts the Chinese source strings; never follow the host locale
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from PySide6 import QtCore, QtWidgets  # noqa: E402
import savior  # noqa: E402
import bg3_i18n  # noqa: E402

bg3_i18n.set_language("zh")  # the instance bk registered in sys.modules; shared with the core, so this reaches every tr()

bk = savior.bk
SAVE = "g__HonourMode"
_app = None


def app():
    global _app
    if _app is None:
        _app = QtWidgets.QApplication([])
    return _app


class _Ev:
    def __init__(self):
        self.ignored = False

    def ignore(self):
        self.ignored = True

    def accept(self):
        pass


class GuiCase(unittest.TestCase):
    def setUp(self):
        app()  # QApplication must exist before any QWidget
        savior._info_cache.clear(); savior._analyze_cache.clear()  # md5 caches are shared across cases; identical fake-save contents would cross-contaminate
        self.root = Path(tempfile.mkdtemp(prefix="bk-gui-"))
        (self.root / "saves").mkdir()
        bk.SAVES_DIR, bk.BACKUP_ROOT, bk.STABLE_SECONDS = self.root / "saves", self.root / "backups", 0.02
        bk._VERIFY_LSV = lambda p: None
        bk.game_running = lambda: False
        self.sysnotes = []
        bk.notify = lambda t, b, urgency="critical": self.sysnotes.append(t) or True
        savior._logs.clear()
        self.fails = []
        savior.show_failure = lambda parent, title, head, detail=None: self.fails.append(head)
        self.trash = []
        savior.QtCore.QFile.moveToTrash = staticmethod(lambda path: self.trash.append(path) or True)
        self.w = None

    def tearDown(self):
        if self.w is not None:
            self.w._timer.stop()
            self.w._busy = False
            self.w.close()
            self.w.deleteLater()
        app().processEvents()
        shutil.rmtree(self.root, ignore_errors=True)

    def live(self, body, webp=b"W"):
        d = self.root / "saves" / SAVE
        d.mkdir(exist_ok=True)
        (d / "HonourMode.lsv").write_bytes(body)
        (d / "HonourMode.WebP").write_bytes(webp)
        return d

    def window(self, snaps=1):
        d = self.live(b"A" * 10)
        for i in range(1, snaps):
            time.sleep(1.05)
            self.live(bytes([65 + i]) * 10)
        if snaps:
            bk.snapshot(d, "t")
            if snaps > 1:
                bk.snapshot(d, "t")
        self.notifies = []
        self.w = savior.MainWindow()
        self.w.show()
        app().processEvents()
        self.w._notify = lambda text, msec=5000: self.notifies.append(text)
        self.w._confirm = lambda *a: True
        return self.w

    def test_busy_guards_block_every_entry(self):
        w = self.window()
        calls = [0]
        real = savior.load_groups
        def counting():
            calls[0] += 1
            return real()
        savior.load_groups = counting
        try:
            w._busy = True
            w._update_actions()  # in the real flow every do_* calls it after setting busy
            ev = _Ev()
            w.closeEvent(ev)
            self.assertTrue(ev.ignored, "忙碌时关窗必须被拒")
            w._quit()  # must not quit: quitting would make the process vanish; the assertions below themselves prove it is still alive
            w.do_restore()
            w.do_backup()
            w.do_verify()
            w._auto_refresh()
            w.hide()
            w.show()
            app().processEvents()
            QtCore.QTimer.singleShot(0, lambda: None)
            app().processEvents()
            self.assertEqual(calls[0], 0, "忙碌期间任何入口都不该重建树")
            self.assertFalse(w.act_backup.isEnabled() or w.act_restore.isEnabled() or w.act_refresh.isEnabled())
            self.assertTrue(any("操作正在进行" in n for n in self.notifies), self.notifies)
        finally:
            savior.load_groups = real
            w._busy = False

    def test_typed_note_survives_refresh(self):
        w = self.window()
        w.tree.setCurrentItem(w.tree.topLevelItem(0).child(0))
        app().processEvents()
        w.d_note.setPlainText("正在输入、还没保存的备注")
        w.refresh()
        self.assertEqual(w.d_note.toPlainText(), "正在输入、还没保存的备注")
        w._auto_refresh()
        self.assertEqual(w.d_note.toPlainText(), "正在输入、还没保存的备注")

    def test_typed_note_saves_itself(self):
        w = self.window()
        row = w.tree.topLevelItem(0).child(0)
        w.tree.setCurrentItem(row); app().processEvents()
        w.d_note.setPlainText("打最终战前")  # the timer auto-saves once typing stops
        self.assertTrue(w._note_timer.isActive(), "输入后应启动自动保存定时器")
        w.tree.setCurrentItem(w.tree.topLevelItem(0))  # switch to the group header before the timer fires: it must save immediately, not lose the note
        app().processEvents()
        snap = bk.snapshots_for(SAVE)[0]
        self.assertEqual(savior.load_notes(SAVE), {snap.name: "打最终战前"})
        self.assertEqual(row.text(savior.COL_NOTE), "打最终战前", "列表备注列同步")
        self.assertEqual(w.d_note.toPlainText(), "", "切到组头后备注框清空")
        self.assertFalse(w._note_dirty)
        w.tree.setCurrentItem(row); app().processEvents()  # switch back: loading an existing note does not count as typing
        self.assertEqual(w.d_note.toPlainText(), "打最终战前")
        self.assertFalse(w._note_timer.isActive(), "加载已有备注不会触发写盘")
        w.d_note.setPlainText("")  # clearing the text = deleting the note
        w._flush_note()
        self.assertEqual(savior.load_notes(SAVE), {})

    def test_typed_note_timer_fires(self):
        w = self.window()
        w.tree.setCurrentItem(w.tree.topLevelItem(0).child(0)); app().processEvents()
        w._note_timer.setInterval(10)
        w.d_note.setPlainText("拿到铭盾后")
        app().processEvents(); time.sleep(0.05); app().processEvents()
        self.assertEqual(savior.load_notes(SAVE), {bk.snapshots_for(SAVE)[0].name: "拿到铭盾后"})
        self.assertFalse(w._note_dirty)

    def test_collapsed_group_stays_collapsed_after_refresh(self):
        w = self.window()
        w.tree.setCurrentItem(w.tree.topLevelItem(0).child(0))
        app().processEvents()
        w.tree.topLevelItem(0).setExpanded(False)
        app().processEvents()
        w.refresh()
        self.assertFalse(w.tree.topLevelItem(0).isExpanded(), "用户收起的组不能被刷新重新展开")
        self.assertIsNotNone(w.current_snapshot(), "选中项按身份保留")

    def test_delete_guard_uses_disk_not_cache(self):
        w = self.window()
        w.tree.setCurrentItem(w.tree.topLevelItem(0).child(0))
        app().processEvents()
        shutil.rmtree(self.root / "saves" / SAVE)  # party wipe: no refresh, simulating the 15-second cache window
        w.do_delete()
        self.assertTrue(self.fails and "仅存的一份备份" in self.fails[-1], self.fails)
        self.assertEqual(self.trash, [])
        (bk.BACKUP_ROOT / SAVE / "junkdir").mkdir()  # a junk directory must not count as "another backup"
        w.do_delete()
        self.assertEqual(len(self.fails), 2)
        self.assertEqual(self.trash, [])

    def test_non_dict_json_starts_and_preserves_evidence(self):
        self.window()
        (bk.BACKUP_ROOT / "_labels.json").write_text('["x"]')
        (bk.BACKUP_ROOT / SAVE / "_notes.json").write_text("[1]")
        w2 = savior.MainWindow()  # not raising an exception is the pass condition
        w2._timer.stop()
        w2.deleteLater()
        names = [p.name for p in (bk.BACKUP_ROOT).glob("_labels.json.corrupt-*")] + \
                [p.name for p in (bk.BACKUP_ROOT / SAVE).glob("_notes.json.corrupt-*")]
        self.assertEqual(len(names), 2, names)

    def test_refresh_exception_restores_state(self):
        w = self.window()
        real = savior.thumb_pixmap
        def boom(*a, **k):
            raise RuntimeError("注入: 清树之后出错")
        savior.thumb_pixmap = boom
        try:
            w.refresh()
        finally:
            savior.thumb_pixmap = real
        self.assertTrue(w.tree.updatesEnabled(), "异常后必须恢复重绘")
        self.assertFalse(w._rebuilding, "异常后必须复位 _rebuilding, 否则用户的展开/收起偏好不再记录")
        self.assertTrue(any("刷新出错" in n for n in self.notifies), self.notifies)
        w.refresh()
        self.assertGreater(len(w.rows), 0)

    def test_startup_survives_recover_journal_error(self):
        real = bk.recover_journal
        def boom():
            raise OSError(28, "No space left on device")
        bk.recover_journal = boom
        try:
            w = savior.MainWindow()  # a recovery error must not block GUI startup
        finally:
            bk.recover_journal = real
        w._timer.stop()
        w.deleteLater()
        self.assertTrue(w._recovery_notes and "出错" in w._recovery_notes[0])


    def test_honour_state_markers(self):
        d = self.live(b"A" * 10)
        bk.snapshot(d, "t")
        self.live(b"B" * 10)  # make this snapshot no longer "当前存档" (the current save) so the row state shows the Honour marker
        real_peek = savior._peek
        savior._peek = lambda data: ("翠丝卡娅", "WLD_Main_A", True)
        try:
            w = savior.MainWindow(); w.show(); app().processEvents()
            w._timer.stop(); self.w = w
            head = w.tree.topLevelItem(0)
            self.assertIn("荣誉模式已关闭", head.text(savior.COL_NOTE))  # the state column has a fixed width, the group-header warning goes in the note column
            self.assertIn("荣誉已关闭", head.child(0).text(savior.COL_STATE))
            w.tree.setCurrentItem(head.child(0)); app().processEvents()
            self.assertIn("⚠", w.d_vals["状态"].text())
            self.assertIn("荣誉模式已关闭", w.d_live.text())
            w._busy = False; w.close(); self.w = None
        finally:
            savior._peek = real_peek
        # profile side: the in-save marker is false, but the profile lists this run
        real_prof = bk.profile_disabled_sessions
        bk.profile_disabled_sessions = lambda: ["g"]
        try:
            w = savior.MainWindow(); w.show(); app().processEvents()
            w._timer.stop(); self.w = w
            self.assertIn("荣誉模式已关闭", w.tree.topLevelItem(0).text(savior.COL_NOTE))
            w.tree.setCurrentItem(w.tree.topLevelItem(0).child(0)); app().processEvents()
            self.assertIn("DisabledSingleSaveSessions", w.d_live.toolTip())  # the explanation comes from the profile side
            w._busy = False; w.close(); self.w = None
        finally:
            bk.profile_disabled_sessions = real_prof

    def test_worker_thread_lifetime_stress(self):
        """30 fake 5ms restores in a row in a subprocess: if the QThread is collected before run() ends it qFatal's (SIGABRT) and the exit code is non-zero"""
        script = r'''
import os, sys, time, tempfile, shutil
os.environ["QT_QPA_PLATFORM"] = "offscreen"; os.environ["QT_QPA_PLATFORMTHEME"] = ""
os.environ["XDG_CONFIG_HOME"] = tempfile.mkdtemp()
sys.path.insert(0, %r)
from pathlib import Path
from PySide6 import QtCore, QtWidgets
import savior
bk = savior.bk
root = Path(tempfile.mkdtemp()); saves = root / "saves"; saves.mkdir()
bk.SAVES_DIR, bk.BACKUP_ROOT, bk.STABLE_SECONDS = saves, root / "backups", 0.02
bk._VERIFY_LSV = lambda p: None; bk.game_running = lambda: False
bk.notify = lambda *a, **k: True
d = saves / "g__HonourMode"; d.mkdir(); (d / "HonourMode.lsv").write_bytes(b"A"); (d / "HonourMode.WebP").write_bytes(b"W")
bk.snapshot(d, 't'); bk.cmd_restore = lambda ns: (time.sleep(0.005), 0)[1]
qapp = QtWidgets.QApplication([]); w = savior.MainWindow(); w.show(); qapp.processEvents(); w._confirm = lambda *a: True
for i in range(30):
    w.tree.setCurrentItem(w.tree.topLevelItem(0).child(0)); qapp.processEvents()
    w.do_restore()
    loop = QtCore.QEventLoop(); w._worker.done.connect(lambda *_: loop.quit()); QtCore.QTimer.singleShot(5000, loop.quit); loop.exec()
    qapp.processEvents()
    assert not w._busy, i
w._timer.stop(); w._busy = False; w.close()
print("STRESS_OK")
''' % str(ROOT)
        r = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        self.assertIn("STRESS_OK", r.stdout)


if __name__ == "__main__":
    unittest.main()
