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


# Chinese source string → English. Keys must match the strings in the code exactly (including {0} placeholders);
# tests/test_i18n.py fails when a tr() key in the code has no entry here, or when a value keeps Chinese or loses a placeholder.
EN = {
    # ---- names and window chrome ----
    "荣誉救星": "Honour Savior",
    "BG3 荣誉救星": "BG3 Honour Savior",
    "主操作": "Main Actions",
    "关于 荣誉救星": "About Honour Savior",
    "<p><b>荣誉救星</b></p><p>BG3 荣誉模式存档备份工具(PySide6)</p>":
        "<p><b>Honour Savior</b></p><p>BG3 Honour Mode save backup tool (PySide6)</p>",

    # ---- actions and menus ----
    "立即备份": "Back Up Now",
    "恢复…": "Restore…",
    "恢复": "Restore",
    "移到回收站…": "Move to Trash…",
    "移到回收站": "Move to Trash",
    "刷新": "Refresh",
    "菜单": "Menu",
    "显示状态栏(&A)": "Show &Status Bar",
    "校验所有备份…": "Verify All Backups…",
    "显示主窗口": "Show Main Window",
    "退出(&Q)": "&Quit",
    "退出": "Quit",
    "取消": "Cancel",

    # ---- tree headers and width anchors ----
    "时间": "Time",
    "地点": "Location",
    "大小": "Size",
    "状态": "Status",
    "备注": "Note",
    "角色": "Character",
    "编号": "Index",
    "2025年12月30日": "12-30 23:59",  # width anchor: the widest fmt_when output in English
    "下城区": "Lower City",
    "现场存档 今天 23:59:59": "Live save Today 23:59:59",
    "无现场存档, 可恢复重建": "No live save, restorable",

    # ---- detail panel ----
    "现场存档:": "Live save:",
    "备注:": "Note:",
    "给这个备份留一句话, 停下就自动保存(如: 打最终战前 / 拿到铭盾后)":
        "Leave a note for this backup; it saves itself shortly after you stop typing (e.g. before the final battle / after getting that shield)",

    # ---- placeholder page and thumbnails ----
    "还没有备份": "No backups yet",
    "点击“立即备份”保存当前的荣誉模式存档。": "Click \"Back Up Now\" to back up the current Honour Mode save.",
    "未找到荣誉模式存档。启动游戏并开始荣誉模式后，点“刷新”重新检测。":
        "No Honour Mode save found. Start the game and begin an Honour Mode run, then click \"Refresh\" to look again.",
    "(无截图)": "(no screenshot)",
    "(该局没有备份)": "(no backups for this run)",
    "(该备份无 WebP 截图)": "(no WebP screenshot in this backup)",

    # ---- status bar ----
    "游戏运行中, 无法恢复": "Game running, cannot restore",
    "游戏未运行": "Game not running",
    "守护运行中": "Daemon running",
    "守护未运行": "Daemon not running",
    "未找到游戏存档": "No game save",
    "未找到游戏存档, 可从备份恢复": "No game save, restorable from backups",

    # ---- group and row states ----
    "⚠ 荣誉模式已关闭": "⚠ Honour Mode off",
    "  ⚠ 荣誉模式已关闭": "  ⚠ Honour Mode off",
    "  ⚠ 荣誉模式已关闭(存档标记)": "  ⚠ Honour Mode off (in-save flag)",
    "荣誉已关闭": "Honour off",
    "当前存档": "Current save",
    "当前存档内容": "Current save content",
    "有现场存档": "Live save present",
    "无现场存档": "No live save",
    "无现场存档, 也无备份": "No live save, no backups",
    "现场存档 {0}": "Live save {0}",
    "{0} (缺少 .lsv)": "{0} (missing .lsv)",
    "{0} 份": "{0} snapshots",

    # ---- dialogs, failure boxes, in-app hints ----
    "上次未完成的恢复已处理": "Unfinished restore handled",
    "恢复备份": "Restore Backup",
    "备份体检": "Backup Health Check",
    "保存备注": "Save Note",
    "(无输出)": "(no output)",
    "(没有输出)": "(no output)",
    "(没有日志)": "(no logs)",
    "操作正在进行, 完成后再退出": "An operation is in progress; quit after it finishes",
    "操作正在进行, 完成后再关窗口": "An operation is in progress; close the window after it finishes",
    "备份索引异常, 请刷新后重试": "Backup index inconsistent; refresh and try again",
    "恢复备份 {0}？": "Restore backup {0}?",
    "恢复没有完成, 请先不要启动游戏。": "The restore did not finish; do not start the game yet.",
    "把备份 {0} 移到回收站？": "Move backup {0} to the trash?",
    "无法把备份 {0} 移到回收站。备份没有被改动, 请稍后重试。":
        "Could not move backup {0} to the trash. The backup was not modified; try again shortly.",
    "这是「{0}」仅存的一份备份, 而且这一局已经没有现场存档——删掉它就再也回不来了。不允许删除。":
        "This is the only backup of \"{0}\", and this run no longer has a live save — delete it and it is gone forever. Deletion is not allowed.",
    "当前存档会先原子地换进 _replaced 回收站(任何时刻目录都是完整的), 恢复后逐文件校验, 失败自动回滚。":
        "The current save is first swapped atomically into the _replaced recycle bin (both directories stay complete at every instant); "
        "after the swap every file is verified and a failure rolls back automatically.",
    "现场没有这一局的荣誉存档, 会用这份备份重建存档文件夹, 恢复后逐文件校验。":
        "There is no live Honour save for this run; the save folder will be rebuilt from this backup and verified file by file.",
    "Steam Cloud 在追踪这局存档: 恢复后下次启动游戏会上传, 若 Steam 弹出冲突对话框请选择本地文件; 团灭后恢复建议先离线进游戏做一次新保存再联网。":
        "Steam Cloud is tracking this run's save: the next game launch uploads it, and if Steam shows a conflict dialog pick the local file. "
        "After restoring from a party wipe, start the game offline, make one new save, then go back online.",
    "未找到这一局的现场存档(团灭或手动删除), 可从下面的备份重建":
        "No live save found for this run (party wipe or manual deletion); rebuild it from a backup below",
    "这一局的荣誉模式已被关闭: 存档内 DisabledSingleSave 为真, 或档案 profile8.lsf 的\nDisabledSingleSaveSessions 列了它. 恢复团灭前的快照可还原存档侧标记; 档案侧标记需另行处理.":
        "This run's Honour Mode has been turned off: DisabledSingleSave is true inside the save, or profile8.lsf's\n"
        "DisabledSingleSaveSessions lists it. Restoring a pre-wipe snapshot reverts the in-save flag; the profile-side flag needs separate handling.",
    "不要以 root 运行本程序: 会在游戏存档目录和备份区留下 root 文件。":
        "Do not run this program as root: it would leave root-owned files in the game save directory and the backup area.",
    "游戏运行中, 无法恢复; 请先退出游戏": "Game running, cannot restore; exit the game first",
    "若游戏里的存档列表没有刷新, 重启一次游戏": "If the in-game save list did not refresh, restart the game once",
    "存档内容与最近一份备份相同, 未重复创建": "Save content matches the newest backup; no duplicate created",
    "刚刚已生成过同一秒的备份, 未重复创建": "A same-second backup was just created; no duplicate",
    "没有生成新的备份。": "No new backup was created.",
    "没有生成新的备份。存档持续写入超过 30 秒, 等游戏保存结束后再试一次。":
        "No new backup was created. The save kept changing for over 30 seconds; try again after the game finishes saving.",
    "这一局没有现场存档(团灭或手动删除), 没有可备份的内容。":
        "This run has no live save (party wipe or manual deletion); there is nothing to back up.",
    "没有找到荣誉模式存档, 没有可备份的内容。": "No Honour Mode save found; there is nothing to back up.",
    "备注没能写入 {0}/_notes.json。文字还在框里, 下次会再试。":
        "The note could not be written to {0}/_notes.json. The text is still in the box and will be retried.",
    "备份时出错: {0}": "Error while backing up: {0}",
    "刷新出错: {0!r}; 下次自动刷新会重试": "Refresh error: {0!r}; the next automatic refresh will retry",
    "启动时复原上次未竟的恢复出错: {0!r}。请检查备份区的 _journal/ 目录。":
        "Error while recovering the unfinished restore at startup: {0!r}. Check the backup area's _journal/ directory.",

    # ---- progress messages ----
    "正在备份(等待存档稳定)…": "Backing up (waiting for the save to stabilise)…",
    "正在恢复(复制 + 校验 + 原子替换)…": "Restoring (copy + verify + atomic swap)…",
    "正在校验所有备份…": "Verifying all backups…",

    # ---- in-game location names ----
    "荒野": "Wilderness",

    # ---- timestamp formats (keys are strftime patterns) ----
    "%m月%d日 %H:%M": "%m-%d %H:%M",
    "%Y年%m月%d日": "%Y-%m-%d",
    "%m月%d日 %H:%M:%S": "%m-%d %H:%M:%S",
    "今天 {0}": "Today {0}",
    "昨天 {0}": "Yesterday {0}",
    "前天 {0}": "2 days ago {0}",

    # ---- status-line composites ----
    "备份: {0} 份, 共 {1:.0f} MB (上限 {2} 份/局)": "Backups: {0}, {1:.0f} MB total (cap {2} per run)",

    # ---- system notifications (core) ----
    "{0} 的荣誉存档已消失": "{0}'s Honour save has vanished",
    "最近备份: {0}。团灭或手动删除都会这样; 退出游戏后打开「荣誉救星」即可恢复。":
        "Latest backup: {0}. A party wipe or a manual deletion looks like this; quit the game and open Honour Savior to restore.",
    "无": "none",
    "{0} 的自动备份未成功": "{0}: automatic backup failed",
    "存档 {0} 本次快照被放弃(持续写入超时或校验不过); 下次检测到变化时再试。":
        "The snapshot of save {0} was abandoned this round (the save kept changing past the timeout or the check failed); "
        "it retries when the next change is detected.",
    "{0} 的自动备份出错": "{0}: automatic backup error",
    "{0} 的恢复失败": "{0}: restore failed",
    "{0} 的恢复需要人工处理": "{0}: restore needs manual attention",
    "自动复原失败, 现场存档目录: {0}; 旧存档可能在 {1}":
        "Automatic recovery failed, live save directory: {0}; the old save may be at {1}",
    "已回滚到恢复前的存档。": "Rolled back to the pre-restore save.",
    "现场存档未改动。": "The live save was not modified.",
    "自动复原未成功, 请打开「荣誉救星」检查。": "Automatic recovery did not succeed; open Honour Savior to check.",
    "{0} 的荣誉模式已被关闭": "{0}: Honour Mode has been turned off",
    "{0}。多半是团灭后选了「以自定义模式继续」。退出游戏后打开「荣誉救星」恢复团灭前的快照; 存档侧标记会随之还原, 档案侧的标记需另行处理(复活功能未实现)。":
        "{0}. Usually the player chose to continue in Custom Mode after a party wipe. Quit the game and open Honour Savior "
        "to restore a pre-wipe snapshot; the in-save flag is restored with it, the profile-side flag needs separate handling (no revive feature yet).",
    "档案 profile8.lsf 把这一局列进了 DisabledSingleSaveSessions":
        "profile8.lsf lists this run in DisabledSingleSaveSessions",
    "存档内 DisabledSingleSave 为真(已被转为自定义模式)":
        "DisabledSingleSave is true inside the save (converted to Custom Mode)",
}
