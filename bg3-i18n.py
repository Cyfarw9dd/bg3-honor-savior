#!/usr/bin/env python3
"""界面与通知的语言选择(标准库, 零依赖).

源字符串在代码里保持中文; 非中文 locale 下 tr() 按字典换成英文. 语言由 BG3_LANG(zh|en, 显式覆盖)
决定, 否则看 LC_ALL / LC_MESSAGES / LANG, 再不行看系统 locale: 以 zh 开头 → 中文, 其它 → 英文.
只用于用户看得到的文字(界面、对话框、系统通知); 日志与 CLI 输出不翻."""
import locale
import os

_lang = None


def language() -> str:
    """当前语言: "zh" 或 "en"(首次调用时决定并缓存)"""
    global _lang
    if _lang is None:
        _lang = detect()
    return _lang


def set_language(lang):
    """强制语言(测试用; None 重新探测)"""
    global _lang
    _lang = lang


def detect() -> str:
    forced = os.environ.get("BG3_LANG", "").strip().lower()
    if forced.startswith("zh"):
        return "zh"
    if forced.startswith("en"):
        return "en"
    for var in ("LC_ALL", "LC_MESSAGES", "LANG"):
        v = os.environ.get(var, "")
        if v and v not in ("C", "POSIX", "C.UTF-8"):
            return "zh" if v.lower().startswith("zh") else "en"
    try:
        loc = locale.getlocale()[0] or ""
    except Exception:
        loc = ""
    return "zh" if loc.lower().startswith("zh") else "en"


def tr(text: str, *args, **kwargs) -> str:
    """按当前语言输出: 中文 locale 原样, 其它语言查 EN 字典; 带 参数时做 str.format"""
    s = EN.get(text, text) if language() == "en" else text
    try:
        return s.format(*args, **kwargs) if (args or kwargs) else s
    except (IndexError, KeyError):
        return s


# 中文源字符串 → 英文. 键必须与代码里的字符串一字不差(含 {0} 占位).
EN = {}
