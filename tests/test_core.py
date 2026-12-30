#!/usr/bin/env python3
"""核心的安全不变量测试(标准库 unittest, 临时目录里跑, 不碰真实存档与备份区).

运行: python3 -m unittest tests/test_core.py -v
覆盖: 快照校验与丢弃、恢复(正常/团灭重建/拒绝坏备份)、三个断点的崩溃注入与日志恢复、
复核失败自动回滚、恢复锁、守护尊重锁、_replaced 上限与残留清理、LSPK 结构校验、verify 命令。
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
from datetime import datetime
from pathlib import Path

CORE = Path(__file__).resolve().parent.parent / "bg3-honour-backup.py"
INSPECTOR = CORE.with_name("bg3-save-inspect.py")
SAVE = "t__HonourMode"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeDT(datetime):
    """让每次 now() 前进一秒: 快照时间戳不会撞同一秒"""

    _n = 0

    @classmethod
    def now(cls, tz=None):
        _FakeDT._n += 1
        return datetime(2026, 1, 1, 0, 0, _FakeDT._n)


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
        bk._VERIFY_LSV = lambda p: None  # 测试里没有真实 LSPK 包, 结构校验旁路
        bk.game_running = lambda: False
        self.logs, self.notes = [], []
        bk.log = self.logs.append
        bk.notify = lambda t, b: self.notes.append(t) or True

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    # 工具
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

    # 快照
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
        os.geteuid = lambda: 0  # bk.os 就是全局 os 模块, 测试结束必须还原
        try:
            self.assertIsNone(bk.snapshot(d, "t"))
            self.assertEqual(bk.cmd_restore(self.ns()), 1)
        finally:
            os.geteuid = real

    # 恢复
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
        (self.B / "_restore.lock").write_text(json.dumps({"save": SAVE, "pid": 999999}))  # 崩溃后留下的死锁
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

    # 守护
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

    # 维护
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
    """对真实 LSPK 结构的校验器: 用真实快照(只读)验通过, 用篡改样本验拒绝"""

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
        self.assertIn("超出", self.bki.verify_lsv(P(data[: len(data) // 2])))


if __name__ == "__main__":
    unittest.main()
