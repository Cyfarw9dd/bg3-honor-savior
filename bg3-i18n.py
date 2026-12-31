#!/usr/bin/env python3
"""Language selection for the UI and notifications (standard library, zero dependencies).

Source strings stay Chinese in the code; under a non-Chinese locale tr() swaps them for English via a dict. Language is decided by BG3_LANG (zh|en, explicit override),
otherwise by LC_ALL / LC_MESSAGES / LANG, and as a last resort the system locale: starting with zh → Chinese, anything else → English.
Used only for text the user can see (UI, dialogs, system notifications); log messages and CLI output are not translated."""
import locale
import os

_lang = None


def language() -> str:
    """Current language: "zh" or "en" (decided on first call and cached)"""
    global _lang
    if _lang is None:
        _lang = detect()
    return _lang


def set_language(lang):
    """Force the language (for tests; None re-detects)"""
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
    """Output in the current language: as-is under a Chinese locale, other languages look up the EN dict; with args, applies str.format"""
    s = EN.get(text, text) if language() == "en" else text
    try:
        return s.format(*args, **kwargs) if (args or kwargs) else s
    except (IndexError, KeyError):
        return s


# Chinese source string → English. Keys must match the strings in the code exactly (including {0} placeholders).
EN = {}
