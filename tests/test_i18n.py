#!/usr/bin/env python3
"""Tests for bg3_i18n: language detection, tr() behaviour, and EN-dict coverage of every tr() call site in the core and the GUI.

Run: python3 -m unittest tests.test_i18n -v
The coverage test keeps the EN dict from drifting from the code: a new tr() key without an EN entry fails here, not in a user's English session.
The GUI case renders the window under English and asserts the translated strings come out of the dict (dict-driven assertions, so translations can be reworded freely).
"""
import ast
import os
import re
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["QT_QPA_PLATFORMTHEME"] = ""  # offscreen + the kde platform theme combo segfaults
os.environ["XDG_CONFIG_HOME"] = tempfile.mkdtemp(prefix="bk-i18n-xdg-")
os.environ.setdefault("BG3_LANG", "zh")  # the default for these tests; individual cases force a language
sys.path.insert(0, str(ROOT))
import bg3_i18n  # noqa: E402
from bg3_i18n import detect, set_language, tr  # noqa: E402

from PySide6 import QtWidgets  # noqa: E402
import savior  # noqa: E402

CORE = ROOT / "bg3-honour-backup.py"
GUI = ROOT / "savior.py"
EN = bg3_i18n.EN
_app = None

_ENV_KEYS = ("BG3_LANG", "LC_ALL", "LC_MESSAGES", "LANG")


class DetectCase(unittest.TestCase):
    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in _ENV_KEYS}
        set_language(None)

    def tearDown(self):
        for k, v in self._saved.items():
            os.environ[k] = v if v is not None else ""
            if v is None:
                del os.environ[k]
        set_language(None)

    def _env(self, **kw):
        for k in _ENV_KEYS:
            os.environ.pop(k, None)
        os.environ.update(kw)

    def test_bg3_lang_forces_the_language(self):
        self._env(BG3_LANG="zh_TW.UTF-8")
        self.assertEqual(detect(), "zh")
        self._env(BG3_LANG="en_US")
        self.assertEqual(detect(), "en")

    def test_lang_env_decides_when_not_forced(self):
        self._env(LANG="de_DE.UTF-8")
        self.assertEqual(detect(), "en")
        self._env(LANG="zh_HK.big5")
        self.assertEqual(detect(), "zh")
        self._env(LC_ALL="en_GB.UTF-8", LANG="zh_CN.UTF-8")  # LC_ALL wins over LANG
        self.assertEqual(detect(), "en")

    def test_c_locale_falls_through_to_the_system_locale(self):
        import locale as _stdlib_locale
        self._env(LANG="C", LC_ALL="POSIX")
        real = _stdlib_locale.getlocale
        try:
            _stdlib_locale.getlocale = lambda: ("zh_CN", "UTF-8")
            self.assertEqual(detect(), "zh")
            _stdlib_locale.getlocale = lambda: ("en_US", "UTF-8")
            self.assertEqual(detect(), "en")
            _stdlib_locale.getlocale = lambda: (None, None)
            self.assertEqual(detect(), "en")  # nothing known: English, the safer default for UI text
        finally:
            _stdlib_locale.getlocale = real


class TrCase(unittest.TestCase):
    def tearDown(self):
        set_language("zh")

    def test_zh_passes_through_and_formats(self):
        set_language("zh")
        self.assertEqual(tr("无"), "无")
        self.assertEqual(tr("{0} 份", 3), "3 份")
        self.assertEqual(tr("{a}={b}", a=1, b=2), "1=2")

    def test_en_unknown_key_passes_through(self):
        set_language("en")
        self.assertEqual(tr("不存在的键"), "不存在的键")  # a key without an EN entry degrades to Chinese, never crashes

    def test_en_format_failure_returns_the_template(self):
        set_language("en")
        bg3_i18n.EN["__test {0} {1}"] = "__x {0} {1}"
        try:
            self.assertEqual(tr("__test {0} {1}", "only"), "__x {0} {1}")  # IndexError -> unformatted
        finally:
            del bg3_i18n.EN["__test {0} {1}"]

    def test_en_lookup_and_format(self):
        set_language("en")
        bg3_i18n.EN["__测试 {0}"] = "__t {0}"
        try:
            self.assertEqual(tr("__测试 {0}", "v"), "__t v")
        finally:
            del bg3_i18n.EN["__测试 {0}"]

    def test_set_language_overrides_detection_until_reset(self):
        os.environ["BG3_LANG"] = "en"
        set_language("zh")
        self.assertEqual(bg3_i18n.language(), "zh")
        set_language(None)
        self.assertEqual(bg3_i18n.language(), "en")
        os.environ.pop("BG3_LANG", None)
        set_language(None)


def _tr_call_keys(path):
    """First-argument string literals of every tr(...) call in the file, plus the why-literals passed to _warn_honour_off
    (the core looks those up dynamically with tr(why), so no literal appears at a tr call site)."""
    keys = []
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else None)
        if name in ("tr", "_warn_honour_off"):
            arg = node.args[0 if name == "tr" else 1]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                keys.append((path.name, arg.value))
    return keys


# Keys that reach tr() through variables, invisible to the AST scan: the detail-form loop's "角色"/"编号"
# and the LEVEL_ZH values. Listed here so they cannot drift silently.
DYNAMIC_KEYS = ("角色", "编号", "荒野", "下城区")


_PLACEHOLDER = re.compile(r"\{(\d+)(?::[^}]*)?\}")


def _app_obj():
    app = QtWidgets.QApplication.instance()  # reuse test_gui's when both run in one process; a second instance would abort
    if app is None:
        app = QtWidgets.QApplication([])
    return app


class EnglishGuiCase(unittest.TestCase):
    """Build the window under English and check the rendered strings come from the EN dict.
    The assertions compare against EN values, not hand-written English, so translations can be reworded without touching this file."""

    def setUp(self):
        _app_obj()  # QApplication must exist before any QWidget
        savior._info_cache.clear(); savior._analyze_cache.clear()  # md5 caches are shared across cases
        self.root = Path(tempfile.mkdtemp(prefix="bk-i18n-gui-"))
        (self.root / "saves").mkdir()
        bk = savior.bk
        bk.SAVES_DIR, bk.BACKUP_ROOT, bk.STABLE_SECONDS = self.root / "saves", self.root / "backups", 0.02
        bk._VERIFY_LSV = lambda p: None
        bk.game_running = lambda: False
        savior._logs.clear()
        set_language("en")
        self.w = savior.MainWindow()  # built after the language switch: widget texts are set at construction time
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        set_language("zh")
        if getattr(self, "w", None) is not None:
            self.w._timer.stop()
            self.w._busy = False
            self.w.close()
            self.w.deleteLater()
        _app_obj().processEvents()
        shutil.rmtree(self.root, ignore_errors=True)

    def test_shared_instance_reaches_core_and_gui(self):
        # one bg3_i18n instance for both: set_language (tests) and the locale reach every tr() caller
        self.assertIs(savior.tr, savior.bk.tr)
        self.assertIs(savior.bk.tr, bg3_i18n.tr)

    def test_chrome_renders_from_the_dict(self):
        w = self.w
        self.assertEqual(w.windowTitle(), EN["荣誉救星"])
        self.assertEqual(w.ph_title.text(), EN["还没有备份"])
        self.assertEqual(w.ph_btn.text(), EN["刷新"])  # no saves found: the placeholder offers a refresh
        self.assertEqual(w.s_game_t.text(), EN["游戏未运行"])
        self.assertEqual(w.s_save_t.text(), EN["未找到游戏存档"])
        self.assertEqual(w.act_backup.text(), EN["立即备份"])
        self.assertEqual(w.tree.headerItem().text(0), EN["时间"])

    def test_fmt_when_is_english_and_still_formats(self):
        out = savior.fmt_when(time.time())
        self.assertNotIn("今天", out)
        self.assertTrue(out.startswith(EN["今天 {0}"].split("{0}")[0]))


class EnDictCase(unittest.TestCase):
    """Every tr() key the code actually uses must exist in EN, and its value must carry the same positional placeholders."""

    def test_every_tr_key_has_an_entry(self):
        keys = _tr_call_keys(CORE) + _tr_call_keys(GUI)
        keys += [(fname, key) for fname in ("dynamic",) for key in DYNAMIC_KEYS]
        self.assertGreater(len(keys), 40)  # the wiring is really in place, not a handful of leftovers
        missing = sorted({f"{fname}: {key!r}" for fname, key in keys if key not in bg3_i18n.EN})
        self.assertEqual(missing, [], "tr() keys without an EN entry (English sessions would show Chinese):\n" + "\n".join(missing))

    def test_values_are_translated_and_placeholder_compatible(self):
        problems = []
        for key, value in bg3_i18n.EN.items():
            if not value or not isinstance(value, str):
                problems.append(f"empty/invalid value for {key!r}")
                continue
            if any("\u4e00" <= ch <= "\u9fff" for ch in value):
                problems.append(f"untranslated value for {key!r}: {value!r}")
            if sorted(_PLACEHOLDER.findall(key)) != sorted(_PLACEHOLDER.findall(value)):
                problems.append(f"placeholder mismatch {key!r} -> {value!r}")
        self.assertEqual(problems, [], "\n".join(problems))


if __name__ == "__main__":
    unittest.main()
