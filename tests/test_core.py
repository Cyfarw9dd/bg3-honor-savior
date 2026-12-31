#!/usr/bin/env python3
"""Safety-invariant tests for the core (standard-library unittest, run in temp directories, never touching real saves or the backup area).

Run: python3 -m unittest tests/test_core.py -v
Coverage: snapshot validation and discard, restores (normal / rebuild after a party wipe / rejecting a bad backup), crash injection at three points with journal recovery,
automatic rollback when the post-check fails, the restore lock, the daemon respecting the lock, the _replaced cap and stale cleanup, the LSPK structural check, the verify command.
"""
import importlib.util
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from argparse import Namespace
from datetime import datetime, timedelta
import io
import contextlib
import struct
import re
import sys
from pathlib import Path

CORE = Path(__file__).resolve().parent.parent / "bg3-honour-backup.py"
INSPECTOR = CORE.with_name("bg3-save-inspect.py")
SAVE = "t__HonourMode"

os.environ.setdefault("BG3_LANG", "zh")  # this suite asserts the Chinese source strings; never follow the host locale
sys.path.insert(0, str(CORE.parent))
import bg3_i18n  # noqa: E402  (the same instance the core's _load_tr registers in sys.modules)

bg3_i18n.set_language("zh")


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeDT(datetime):
    """Advance now() by one second per call: snapshot timestamps never collide within the same second"""

    _n = 0

    @classmethod
    def now(cls, tz=None):
        _FakeDT._n += 1
        return datetime(2026, 1, 1) + timedelta(seconds=_FakeDT._n)  # accumulates by seconds, unaffected by the 59-second cap


class CoreCase(unittest.TestCase):
    def setUp(self):
        self.bk = _load("bk_core", CORE)
        self.bk.datetime = _FakeDT
        self.root = Path(tempfile.mkdtemp(prefix="bk-test-"))
        self.saves = self.root / "saves"
        self.saves.mkdir()
        self.B = self.root / "backups"
        bk = self.bk
        bk.SAVES_DIR, bk.BACKUP_ROOT, bk.STABLE_SECONDS = self.saves, self.B, 0.02
        bk._VERIFY_LSV = lambda p: None  # no real LSPK package in the tests, the structural check is bypassed
        bk.game_running = lambda: False
        self.logs, self.notes = [], []
        bk.log = self.logs.append
        bk.notify = lambda t, b: self.notes.append(t) or True

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    # helpers
    def live(self, body, webp=b"W"):
        d = self.saves / SAVE
        d.mkdir(exist_ok=True)
        (d / "HonourMode.lsv").write_bytes(body)
        (d / "HonourMode.WebP").write_bytes(webp)
        return d

    def live_body(self):
        f = self.saves / SAVE / "HonourMode.lsv"
        return f.read_bytes() if f.exists() else None

    def bodies(self, sub):
        d = self.B / sub
        return sorted((p / SAVE / "HonourMode.lsv").read_bytes() for p in d.iterdir() if (p / SAVE).exists()) if d.exists() else []

    def journal(self):
        return sorted(json.loads(p.read_text()) for p in (self.B / "_journal").glob("*.json"))[-1]

    def ns(self, num=1, **kw):
        return Namespace(id=None, num=num, dry_run=False, save=SAVE, **kw)

    # snapshots
    def test_snapshot_has_manifest_and_discards_bad_copies(self):
        bk, d = self.bk, self.live(b"AAA")
        snap = bk.snapshot(d, "t")
        self.assertIsNotNone(snap)
        self.assertEqual(sorted(p.name for p in snap.iterdir()), ["HonourMode.WebP", "HonourMode.lsv", "_manifest.json"])
        self.assertEqual(list(json.loads((snap / "_manifest.json").read_text())["files"]), ["HonourMode.WebP", "HonourMode.lsv"])
        self.live(b"BBB")
        bk._VERIFY_LSV = lambda p: "坏文件"
        self.assertIsNone(bk.snapshot(d, "t"), "结构校验不过必须丢弃")
        bk._VERIFY_LSV = lambda p: None
        self.live(b"CCC")
        orig, n = bk.folder_signature, [0]
        bk.folder_signature = lambda s: (orig(s) if (n.__setitem__(0, n[0] + 1) or n[0] <= 3) else (orig(s)[0] + 1, orig(s)[1]))
        self.assertIsNone(bk.snapshot(d, "t"), "复制期间仍在写入必须丢弃")
        bk.folder_signature = orig
        self.live(b"DDD")
        real = bk.shutil.copytree
        def boom(src, dst, **k):
            Path(dst).mkdir(parents=True)
            (Path(dst) / "partial").write_bytes(b"x")
            raise OSError("ENOSPC")
        bk.shutil.copytree = boom
        self.assertIsNone(bk.snapshot(d, "t"))
        bk.shutil.copytree = real
        self.assertEqual(len(bk.snapshots_for(SAVE)), 1)
        self.assertEqual(list(self.B.glob("*/*.tmp")), [], "丢弃后不能留半截 .tmp")

    def test_snapshot_refuses_root(self):
        bk, d = self.bk, self.live(b"AAA")
        real = os.geteuid
        os.geteuid = lambda: 0  # bk.os is the global os module itself; it must be restored when the test ends
        try:
            self.assertIsNone(bk.snapshot(d, "t"))
            self.assertEqual(bk.cmd_restore(self.ns()), 1)
        finally:
            os.geteuid = real

    # restore
    def test_restore_normal_archives_live_into_replaced(self):
        bk, d = self.bk, self.live(b"AAA")
        bk.snapshot(d, "t")
        self.live(b"LIVE")
        self.assertEqual(bk.cmd_restore(self.ns(1)), 0)
        self.assertEqual(self.live_body(), b"AAA")
        self.assertEqual(self.bodies("_replaced"), [b"LIVE"])
        self.assertEqual(self.journal()["phase"], "done")
        self.assertFalse((self.B / "_restore.lock").exists())
        self.assertFalse((self.B / "_staging").exists())

    def test_restore_rebuilds_wiped_run(self):
        bk, d = self.bk, self.live(b"AAA")
        bk.snapshot(d, "t")
        shutil.rmtree(d)
        self.assertEqual(bk.cmd_restore(self.ns(1)), 0)
        self.assertEqual(self.live_body(), b"AAA")
        self.assertEqual(self.bodies("_replaced"), [])

    def test_restore_refuses_bad_backup_without_touching_live(self):
        bk, d = self.bk, self.live(b"AAA")
        snap = bk.snapshot(d, "t")
        self.live(b"LIVE")
        (snap / "HonourMode.WebP").write_bytes(b"TAMPER")
        self.assertEqual(bk.cmd_restore(self.ns(1)), 1)
        self.assertEqual(self.live_body(), b"LIVE", "预检不过时现场存档必须原封不动")
        (snap / "HonourMode.WebP").unlink()
        (snap / "HonourMode.lsv").unlink()
        self.assertEqual(bk.cmd_restore(self.ns(1)), 1)
        self.assertEqual(self.live_body(), b"LIVE")
        self.assertFalse((self.B / "_replaced").exists() and self.bodies("_replaced"))

    def test_restore_refuses_while_game_runs_or_lock_held(self):
        bk, d = self.bk, self.live(b"AAA")
        bk.snapshot(d, "t")
        bk.game_running = lambda: True
        self.assertEqual(bk.cmd_restore(self.ns(1)), 1)
        bk.game_running = lambda: False
        (self.B / "_restore.lock").write_text(json.dumps({"save": SAVE, "pid": os.getpid()}))
        self.assertEqual(bk.cmd_restore(self.ns(1)), 1, "活锁必须拒绝")
        self.assertTrue((self.B / "_restore.lock").exists(), "别人的锁不能摘")
        (self.B / "_restore.lock").write_text(json.dumps({"save": SAVE, "pid": 999999}))
        self.assertEqual(bk.cmd_restore(self.ns(1)), 0, "死锁应被接管")
        self.assertTrue(bk._pid_alive(1), "EPERM 意味着进程在")

    def _crash_at(self, point, disable_exchange=False):
        bk, d = self.bk, self.live(b"AAA")
        bk.snapshot(d, "t")
        self.live(b"LIVE-" + point.encode())
        bk._FAULT["at"] = point
        ex, bk.exchange_dirs = bk.exchange_dirs, (lambda a, b: False) if disable_exchange else bk.exchange_dirs
        try:
            with self.assertRaises(bk._Crash):
                bk.cmd_restore(self.ns(1))
        finally:
            bk.exchange_dirs = ex
        (self.B / "_restore.lock").write_text(json.dumps({"save": SAVE, "pid": 999999}))  # dead lock left behind by the crash
        notes = bk.recover_journal()
        self.assertEqual(self.live_body(), b"AAA", point)
        self.assertEqual(self.bodies("_replaced"), [b"LIVE-" + point.encode()], point)
        self.assertEqual(self.journal()["phase"], "done", point)
        self.assertFalse((self.B / "_restore.lock").exists())
        self.assertFalse((self.B / "_staging").exists())
        self.assertTrue(any("已自动完成" in n for n in notes), notes)

    def test_crash_recovery_after_exchange(self):
        self._crash_at("after_exchange")

    def test_crash_recovery_after_move_two_step_fallback(self):
        self._crash_at("after_move", disable_exchange=True)

    def test_crash_recovery_after_place(self):
        self._crash_at("after_place")

    def test_rollback_when_post_restore_check_fails(self):
        bk, d = self.bk, self.live(b"AAA")
        bk.snapshot(d, "t")
        self.live(b"LIVE")
        calls, orig = [0], bk.verify_tree
        def vt(root, manifest):
            calls[0] += 1
            return "注入不一致" if calls[0] == 3 else orig(root, manifest)
        bk.verify_tree = vt
        try:
            self.assertEqual(bk.cmd_restore(self.ns(1)), 1)
        finally:
            bk.verify_tree = orig
        self.assertEqual(self.live_body(), b"LIVE", "复核失败必须回到恢复前")
        self.assertEqual(self.journal()["phase"], "rolled_back")
        self.assertTrue(any("恢复失败" in n for n in self.notes))
        self.assertFalse((self.B / "_staging").exists())

    def test_crash_during_copy_leaves_live_untouched(self):
        bk, d = self.bk, self.live(b"AAA")
        bk.snapshot(d, "t")
        self.live(b"LIVE")
        real = bk.verify_tree
        bk.verify_tree = lambda root, m: (_ for _ in ()).throw(bk._Crash("复制后崩")) if root.name == SAVE and "staging" in str(root) else real(root, m)
        try:
            with self.assertRaises(bk._Crash):
                bk.cmd_restore(self.ns(1))
        finally:
            bk.verify_tree = real
        self.assertEqual(self.live_body(), b"LIVE")
        notes = bk.recover_journal()
        self.assertEqual(self.journal()["phase"], "aborted")
        self.assertEqual(self.live_body(), b"LIVE")
        self.assertTrue(any("之前中断" in n for n in notes))

    # daemon
    def test_watch_respects_restore_lock(self):
        bk, d = self.bk, self.live(b"AAA")
        bk.snapshot(d, "t")
        th = threading.Thread(target=bk.cmd_watch, args=(Namespace(interval=0.1),), daemon=True)
        th.start()
        time.sleep(0.5)
        bk.write_lock(SAVE)
        time.sleep(0.2)
        shutil.rmtree(d)
        time.sleep(0.5)
        self.assertEqual(self.notes, [], "持锁期间消失不该报警")
        bk.remove_lock()
        time.sleep(0.5)
        self.assertTrue(any("已消失" in n for n in self.notes), f"解锁后仍缺失要补报警; alive={th.is_alive()} logs={self.logs[-4:]}")
        self.assertTrue(th.is_alive())

    def test_dedupe_thumb_update_keeps_manifest_consistent(self):
        bk, d = self.bk, self.live(b"SAME", b"W1")
        snap = bk.snapshot(d, "t")
        time.sleep(1.1)
        self.live(b"SAME", b"W2")
        self.assertEqual(bk.snapshot(d, "t"), snap, "内容相同应去重")
        self.assertEqual((snap / "HonourMode.WebP").read_bytes(), b"W2")
        self.assertIsNone(bk.verify_snapshot(snap), "替换截图后清单必须同步, 否则 verify/恢复预检误判")
        self.live(b"LIVE")
        self.assertEqual(bk.cmd_restore(self.ns(1)), 0)
        self.assertEqual(self.live_body(), b"SAME")

    def test_concurrent_snapshot_same_second_lands_exactly_one(self):
        bk, d = self.bk, self.live(b"AAA")
        class Frozen(datetime):  # both calls land in the same second
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 1, 1, 0, 0, 0)
        bk.datetime = Frozen
        real = bk.shutil.copytree
        def slow(src, dst, **k):
            real(src, dst, **k)
            time.sleep(0.25)
        bk.shutil.copytree = slow
        results = []
        th = threading.Thread(target=lambda: results.append(bk.snapshot(d, "t")))
        th.start()
        time.sleep(0.05)
        results.append(bk.snapshot(d, "t"))
        th.join()
        bk.shutil.copytree = real
        snaps = bk.snapshots_for(SAVE)
        self.assertEqual(len(snaps), 1, results)
        self.assertTrue(all(r is not None for r in results), "同秒撞车双方都应拿到结果(自己落的或对方落的)")
        self.assertIsNone(bk.verify_snapshot(snaps[0]))
        self.assertEqual(list(self.B.glob("*/*.tmp")) + list(self.B.glob("*/*/*.tmp")), [])

    @staticmethod
    def _lsv(part=0, off2=0, method=3, trailing=0):
        def literals(data):
            n = len(data)
            if n < 15:
                out = bytearray([n << 4])
            else:
                out = bytearray([0xF0]); m = n - 15
                while m >= 255:
                    out.append(255); m -= 255
                out.append(m)
            return bytes(out) + data
        block_data = b"\x28\xb5\x2f\xfd" + b"\0" * 20
        toc = b"HonourMode.lsv\0".ljust(256, b"\0") + struct.pack("<IHBBII", 40, off2, part, 0x20 | method, len(block_data), 100)
        block = literals(toc)
        header = b"LSPK" + struct.pack("<IQI", 18, 40 + len(block_data), 8 + len(block)) + b"\0" * 18 + struct.pack("<H", 1)
        assert len(header) == 40
        return header + block_data + struct.pack("<II", 1, len(block)) + block + b"\0" * trailing

    def test_verify_lsv_rejects_malformed_without_raising(self):
        bki = _load("bki_mal", INSPECTOR)
        class P:
            def __init__(self, b):
                self.b = b
            def read_bytes(self):
                return self.b
        good = self._lsv()
        self.assertIsNone(bki.verify_lsv(P(good)), "手工构造的最小合法包应通过")
        cases = {"part": self._lsv(part=1), "off2": self._lsv(off2=1), "method": self._lsv(method=9),
                 "trailing": self._lsv(trailing=5), "cut": good[:-10]}
        for k, data in cases.items():
            msg = bki.verify_lsv(P(data))
            self.assertIsInstance(msg, str, k)
        idx = b"LSPK" + struct.pack("<IQI", 18, 40, 11) + b"\0" * 18 + struct.pack("<H", 1) + struct.pack("<II", 1, 3) + bytes([0x10, 0x41, 0x42])
        self.assertIsInstance(bki.verify_lsv(P(idx)), str, "截断的 LZ4 块要变成原因字符串而不是 IndexError")

    def test_snapshot_survives_checker_exception(self):
        bk, d = self.bk, self.live(b"AAA")
        def boom(p):
            raise IndexError("校验器 bug")
        bk._VERIFY_LSV = boom
        self.assertIsNone(bk.snapshot(d, "t"))
        self.assertEqual(list(self.B.glob("*/*.tmp")) + list(self.B.glob("*/*/*.tmp")), [], "校验器异常也不能留残骸")

    def test_recover_journal_respects_live_foreign_lock(self):
        bk, d = self.bk, self.live(b"AAA")
        bk.snapshot(d, "t")
        self.live(b"LIVE")
        bk._FAULT["at"] = "after_exchange"
        with self.assertRaises(bk._Crash):
            bk.cmd_restore(self.ns(1))
        (self.B / "_restore.lock").write_text(json.dumps({"save": SAVE, "pid": 1, "since": "2026-01-01T00:00:00"}))
        self.assertEqual(bk.recover_journal(), [], "别人的恢复还在进行, 不能碰它的日志")
        self.assertEqual(self.journal()["phase"], "placing")
        (self.B / "_restore.lock").unlink()
        notes = bk.recover_journal()
        self.assertEqual(self.journal()["phase"], "done")
        self.assertTrue(any("已自动完成" in n for n in notes))

    def test_lock_not_leaked_when_journal_write_fails(self):
        bk, d = self.bk, self.live(b"AAA")
        bk.snapshot(d, "t")
        self.live(b"LIVE")
        real = bk.write_journal
        def boom(stamp, data):
            raise OSError(28, "No space left on device")
        bk.write_journal = boom
        try:
            with self.assertRaises(OSError):
                bk.cmd_restore(self.ns(1))
        finally:
            bk.write_journal = real
        self.assertFalse((self.B / "_restore.lock").exists(), "日志写失败也必须摘锁")
        self.assertEqual(self.live_body(), b"LIVE")

    def test_watch_first_sight_snapshots_changed_save(self):
        bk, d = self.bk, self.live(b"AAA")
        bk.snapshot(d, "t")
        self.live(b"BBB")
        th = threading.Thread(target=bk.cmd_watch, args=(Namespace(interval=0.1),), daemon=True)
        th.start()
        time.sleep(0.6)
        bodies = sorted((p / "HonourMode.lsv").read_bytes() for p in bk.snapshots_for(SAVE))
        self.assertEqual(bodies, [b"AAA", b"BBB"], "守护停机期间的变化要在启动时补拍")

    def test_watch_isolates_per_save_errors_and_logs_once(self):
        bk = self.bk
        self.live(b"AAA")
        d2 = self.saves / "b__HonourMode"
        d2.mkdir(); (d2 / "HonourMode.lsv").write_bytes(b"X"); (d2 / "HonourMode.WebP").write_bytes(b"W")
        real = bk.folder_signature
        def flaky(p):
            if p.name == SAVE:
                raise PermissionError("injected")
            return real(p)
        bk.folder_signature = flaky
        th = threading.Thread(target=bk.cmd_watch, args=(Namespace(interval=0.05),), daemon=True)
        th.start()
        time.sleep(0.3)
        (d2 / "HonourMode.lsv").write_bytes(b"Y")
        time.sleep(0.5)
        bk.folder_signature = real
        self.assertTrue(th.is_alive())
        self.assertEqual(sorted((p / "HonourMode.lsv").read_bytes() for p in bk.snapshots_for("b__HonourMode")), [b"X", b"Y"], "另一局必须正常补拍")
        errs = [l for l in self.logs if "自动快照异常" in l]
        self.assertLessEqual(len(errs), 2, f"同一问题不能每轮记一条: {errs[:3]}")
        self.assertLessEqual(len(self.notes), 1, "同一问题只能通知一次")

    def test_cleanup_skips_staging_of_active_journal(self):
        bk, d = self.bk, self.live(b"AAA")
        bk.snapshot(d, "t")
        self.live(b"LIVE")
        bk._FAULT["at"] = "after_exchange"
        with self.assertRaises(bk._Crash):
            bk.cmd_restore(self.ns(1))
        staging_parent = next((self.B / "_staging").iterdir())
        os.utime(staging_parent, (time.time() - 7200,) * 2)
        self.assertEqual(bk.cleanup_stale_tmp(), 0, "未完结日志引用的暂存(里面有旧现场存档)不能当残留删")
        notes = bk.recover_journal()
        self.assertEqual(self.bodies("_replaced"), [b"LIVE"])
        self.assertTrue(any("已自动完成" in n for n in notes))

    def test_prune_replaced_protects_latest_on_clock_rollback(self):
        bk = self.bk
        rep = self.B / "_replaced"
        for i in range(20):
            (rep / f"2026-07-01-{i:06d}").mkdir(parents=True)
        stamp = "2026-01-01-000000-000000"
        (rep / stamp).mkdir()
        bk.prune_replaced(protect=stamp)
        self.assertTrue((rep / stamp).exists(), "刚替换下来的现场不能因时钟回拨被当旧货删")

    def test_clear_dest_preserves_unknown_content(self):
        bk, d = self.bk, self.live(b"AAA")
        bk.snapshot(d, "t")
        self.live(b"LIVE")
        bk._FAULT["at"] = "after_place"
        with self.assertRaises(bk._Crash):
            bk.cmd_restore(self.ns(1))
        for f in d.iterdir():
            f.unlink()
        (d / "HonourMode.lsv").write_bytes(b"GAME-NEW")  # after the crash the game wrote something new into the live save
        notes = bk.recover_journal()
        self.assertEqual(self.live_body(), b"LIVE")
        aside = list((self.B / "_replaced").glob("*/*-prerollback"))
        self.assertEqual(len(aside), 1)
        self.assertEqual((aside[0] / "HonourMode.lsv").read_bytes(), b"GAME-NEW", "内容未知的现场目录只能挪走留证, 不能删")
        self.assertEqual(self.journal()["phase"], "rolled_back")

    def test_rollback_keeps_dest_when_old_copy_missing(self):
        bk, d = self.bk, self.live(b"AAA")
        bk.snapshot(d, "t")
        self.live(b"LIVE")
        calls, orig = [0], bk.verify_tree
        def vt(root, manifest):  # from the 3rd call on, always "inconsistent": the post-check fails and even the old copy is unrecognizable
            calls[0] += 1
            return "注入不一致" if calls[0] >= 3 else orig(root, manifest)
        bk.verify_tree = vt
        try:
            self.assertEqual(bk.cmd_restore(self.ns(1)), 1)
        finally:
            bk.verify_tree = orig
        self.assertIsNotNone(self.live_body(), "旧档找不到时绝不能把现场路径清空")
        self.assertEqual(self.journal()["phase"], "incomplete")
        self.assertTrue(any("恢复失败" in n for n in self.notes))

    def test_corrupt_manifest_reported_not_backfilled(self):
        bk, d = self.bk, self.live(b"AAA")
        snap = bk.snapshot(d, "t")
        (snap / "_manifest.json").write_text("{truncated")
        self.assertIn("清单损坏", bk.verify_snapshot(snap))
        self.live(b"LIVE")
        self.assertEqual(bk.cmd_restore(self.ns(1)), 1)
        self.assertEqual(self.live_body(), b"LIVE")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = bk.cmd_verify(Namespace(save=None, write_manifests=True))
        self.assertEqual(rc, 1)
        self.assertNotIn("补写清单", buf.getvalue())
        self.assertEqual((snap / "_manifest.json").read_text(), "{truncated", "损坏的清单不能被静默覆盖")

    def test_root_guard_covers_delete_verify_write_and_recover(self):
        bk, d = self.bk, self.live(b"AAA")
        snap = bk.snapshot(d, "t")
        real = os.geteuid
        os.geteuid = lambda: 0
        try:
            self.assertEqual(bk.cmd_delete(Namespace(id=1)), 1)
            self.assertTrue(snap.exists())
            (snap / "_manifest.json").unlink()
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(bk.cmd_verify(Namespace(save=None, write_manifests=True)), 1)
            self.assertFalse((snap / "_manifest.json").exists())
            self.assertEqual(bk.prune_replaced(), 0)
            (snap / "_manifest.json").write_text("{}")
            self.assertEqual(bk.recover_journal()[0][:9], "以 root 运行")
        finally:
            os.geteuid = real


    def test_watch_notifies_once_when_profile_lists_run(self):
        bk, d = self.bk, self.live(b"AAA")
        bk.snapshot(d, "t")
        state = {"list": [SAVE.split("__")[0]]}  # the profile lists session GUIDs, i.e. the part of the folder name before the double underscore
        bk.profile_disabled_sessions = lambda: list(state["list"])
        bk.PROFILE8 = self.root / "profile8.lsf"  # the daemon rereads only when the profile mtime changes: rewrite the temp profile when the list changes
        def set_profile(items):
            state["list"] = items
            bk.PROFILE8.write_bytes(b"changed" + str(time.time_ns()).encode())
        set_profile(state["list"])
        th = threading.Thread(target=bk.cmd_watch, args=(Namespace(interval=0.1),), daemon=True)
        th.start(); time.sleep(0.6)
        hits = [n for n in self.notes if "荣誉模式已被关闭" in n]
        self.assertEqual(len(hits), 1, self.notes)
        set_profile([]); time.sleep(0.4)
        set_profile([SAVE.split("__")[0]]); time.sleep(0.4)
        self.assertEqual(len([n for n in self.notes if "荣誉模式已被关闭" in n]), 2, "档案改回去再列进来要再提醒一次")

    def test_watch_detects_in_save_flag_after_snapshot(self):
        bk, d = self.bk, self.live(b"AAA")
        bk.profile_disabled_sessions = lambda: []
        bk.save_honour_off = lambda p: {"off": True}
        th = threading.Thread(target=bk.cmd_watch, args=(Namespace(interval=0.1),), daemon=True)
        th.start(); time.sleep(0.6)
        self.assertEqual(len(bk.snapshots_for(SAVE)), 1, "首见补拍应成功")
        self.assertEqual(len([n for n in self.notes if "荣誉模式已被关闭" in n]), 1, "快照后发现存档内标记, 只通知一次")

    def test_cmd_honour_readonly(self):
        bk = self.bk
        bk.profile_disabled_sessions = lambda: []
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(bk.cmd_honour(Namespace(save=None)), 0)
        self.assertIn("翠丝卡娅" in buf.getvalue() or "未找到" in buf.getvalue() or "荣誉模式" in buf.getvalue(), [True])

    # maintenance
    def test_prune_replaced_and_stale_tmp(self):
        bk = self.bk
        rep = self.B / "_replaced"
        for i in range(25):
            (rep / f"20260101-{i:06d}").mkdir(parents=True)
        self.assertEqual(bk.prune_replaced(), 5)
        self.assertEqual(len(list(rep.iterdir())), 20)
        old = self.B / SAVE / "20250101-000000.tmp"
        old.mkdir(parents=True)
        os.utime(old, (time.time() - 7200,) * 2)
        fresh = self.B / SAVE / "20250101-000001.tmp"
        fresh.mkdir()
        self.assertEqual(bk.cleanup_stale_tmp(), 1)
        self.assertTrue(fresh.exists() and not old.exists())

    def test_verify_reports_tampered_snapshot(self):
        bk, d = self.bk, self.live(b"AAA")
        snap = bk.snapshot(d, "t")
        import contextlib, io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(bk.cmd_verify(Namespace(save=None, write_manifests=False)), 0)
        (snap / "HonourMode.WebP").write_bytes(b"TAMPER")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(bk.cmd_verify(Namespace(save=SAVE, write_manifests=False)), 1)
        self.assertIn("清单不符", buf.getvalue())


class LsvStructureCase(unittest.TestCase):
    """Validator against the real LSPK structure: real snapshots (read-only) must pass, tampered samples must be rejected"""

    def setUp(self):
        self.bki = _load("bki_core", INSPECTOR)

    def test_rejects_garbage(self):
        real = sorted((Path.home() / "backups/bg3-honour").glob("*__HonourMode/*/HonourMode.lsv"))
        if not real:
            self.skipTest("本机没有真实快照")
        data = real[-1].read_bytes()
        self.assertIsNone(self.bki.verify_lsv(real[-1]))

        class P:
            def __init__(self, b):
                self.b = b
            def read_bytes(self):
                return self.b
        self.assertIn("过短", self.bki.verify_lsv(P(b"\x00" * 20)))
        self.assertIn("签名", self.bki.verify_lsv(P(b"XSPK" + data[4:])))
        self.assertRegex(self.bki.verify_lsv(P(data[: len(data) // 2])), "超出|不合法|不自洽")

if __name__ == "__main__":
    unittest.main()



class LsfCase(unittest.TestCase):
    """LSF v7 read-only decoder: verified against real local files (read-only); skipped when there are no real files"""

    def setUp(self):
        self.bki = _load("bki_lsf", INSPECTOR)
        pub = _load("bk_lsf", CORE).SAVES_DIR.parent.parent  # follows the core's library discovery, so a game installed in another library is also covered
        self.profile = pub / "profile8.lsf"
        self.lives = sorted((pub / "Savegames/Story").glob("*__HonourMode/HonourMode.lsv"))
        if not self.profile.exists() or not self.lives:
            self.skipTest("本机没有 BG3 档案或荣誉存档")

    def test_profile_disabled_sessions(self):
        data = self.profile.read_bytes()
        nodes = self.bki.read_lsf(data)
        names = [n["name"] for n in nodes]
        self.assertIn("DisabledSingleSaveSessions", names)
        sessions = self.bki.profile_disabled_sessions(data)
        self.assertTrue(all(re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", s) for s in sessions), sessions)

    def test_save_honour_state_matches_folder(self):
        lsv = self.lives[-1]
        entries = self.bki.peek_entries(lsv.read_bytes(), {"meta.lsf", "SaveInfo.json"})
        self.assertEqual(set(entries), {"meta.lsf", "SaveInfo.json"})
        state = self.bki.save_honour_state(entries["meta.lsf"])
        self.assertEqual(state["session"], lsv.parent.name.split("__")[0])
        self.assertTrue(state["leader"])
        self.assertIn(state["single_save_disabled"], (True, False))
        self.assertEqual(state["dishonor"], "00000000-0000-0000-0000-000000000000")

    def test_rejects_garbage(self):
        with self.assertRaises(ValueError):
            self.bki.read_lsf(b"\x00" * 64)
        with self.assertRaises(ValueError):
            self.bki.read_lsf(b"LSOF" + struct.pack("<I", 6) + b"\x00" * 60)


class SavesDirCase(unittest.TestCase):
    """Saves-directory resolution: BG3_SAVES_DIR > the library in libraryfolders.vdf holding 1086940 > the default library"""

    VDF = ('"libraryfolders"\n{\n\t"0"\n\t{\n\t\t"path"\t\t"/home/a/.local/share/Steam"\n\t\t"apps"\n\t\t{\n\t\t\t"570"\t\t"1"\n\t\t}\n\t}\n'
           '\t"1"\n\t{\n\t\t"path"\t\t"/games/SteamLibrary"\n\t\t"apps"\n\t\t{\n\t\t\t"1086940"\t\t"128892234567"\n\t\t}\n\t}\n}\n')
    REL = ("steamapps/compatdata/1086940/pfx/drive_c/users/steamuser/AppData/Local/Larian Studios/"
           "Baldur's Gate 3/PlayerProfiles/Public/Savegames/Story")

    def setUp(self):
        self.bk = _load("bk_savesdir", CORE)
        self.home = Path(tempfile.mkdtemp(prefix="bk-paths-"))
        (self.home / ".local/share/Steam/steamapps").mkdir(parents=True)
        self.vdf = self.home / ".local/share/Steam/steamapps/libraryfolders.vdf"
        os.environ.pop("BG3_SAVES_DIR", None)  # if the variable is set in the real environment it would leak into the cases

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def test_env_var_wins(self):
        self.vdf.write_text(self.VDF)
        self.assertEqual(self.bk._saves_dir(env="/elsewhere/Story", vdf=self.vdf, home=self.home), Path("/elsewhere/Story"))
        os.environ["BG3_SAVES_DIR"] = "/from/env"
        self.assertEqual(self.bk._saves_dir(vdf=self.vdf, home=self.home), Path("/from/env"))

    def test_library_holding_the_game_wins_over_default(self):
        self.vdf.write_text(self.VDF)
        self.assertEqual(self.bk._saves_dir(vdf=self.vdf, home=self.home), Path("/games/SteamLibrary") / self.REL)

    def test_falls_back_to_default_library(self):
        default = self.home / ".local/share/Steam" / self.REL
        self.assertEqual(self.bk._saves_dir(vdf=self.vdf, home=self.home), default)  # the listing does not exist
        self.vdf.write_text(self.VDF.replace("1086940", "440"))
        self.assertEqual(self.bk._saves_dir(vdf=self.vdf, home=self.home), default)  # the game is not in the listing
        self.vdf.write_text('"libraryfolders"\n{\n\t"0"\n\t{\n\t\t"path"\t\t"/games/SteamLibrary"\n\t\t"apps"\n\t\t{\n\t\t\t"1086940"\t\t"1"\n\t\t}\n\t}\n}\n')
        self.assertEqual(self.bk._saves_dir(vdf=self.vdf, home=self.home), Path("/games/SteamLibrary") / self.REL)  # single library, and when no next "path" follows the match must run to the end
