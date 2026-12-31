#!/usr/bin/env python3
"""BG3 Honour Mode save backup — TUI

Dependencies: Python standard library only (curses); reuses all the logic from bg3-honour-backup.py
Keys: ↑/↓ or j/k move | Enter confirm/restore | b back up now | d delete the selected backup
      r refresh | q back/quit
"""
import curses
import hashlib
import locale
import os
import shutil
import sys
from argparse import Namespace
from datetime import datetime
from importlib import util as importutil

BK_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'bg3-honour-backup.py')
_spec = importutil.spec_from_file_location('bk', BK_PATH)
bk = importutil.module_from_spec(_spec)
_spec.loader.exec_module(bk)

_logs = []
bk.log = lambda msg: _logs.append(str(msg))  # collect log messages to show in the TUI

# Reuse the save unpacker
_INS = importutil.spec_from_file_location(
    'bki', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'bg3-save-inspect.py'))
bki = importutil.module_from_spec(_INS)
_INS.loader.exec_module(bki)

# Confirmed location display names; unconfirmed ones show the internal name, no guessing
LEVEL_ZH = {
    'WLD_Main_A': '荒野',
    'CTY_Main_A': '下城区',
}


def level_zh(level):
    if not level:
        return ''
    return LEVEL_ZH.get(level, level)


# ---------- Save content parsing (md5 cache) ----------

import io
import json
import struct as _struct
from datetime import timedelta
from compression import zstd as _zstd

_info_cache = {}  # md5 -> (character name, location)


def _peek(data):
    """Parse .lsv bytes: unpack only meta.lsf + SaveInfo.json"""
    out = {}
    try:
        flist_off, = _struct.unpack_from('<Q', data, 8)
        num, comp = _struct.unpack_from('<II', data, flist_off)
        toc = bki.lz4_decode(data[flist_off+8:flist_off+8+comp], num*272)
        for k in range(num):
            o = k*272
            name = toc[o:o+256].split(b'\x00')[0].decode('ascii', 'replace')
            if name not in ('meta.lsf', 'SaveInfo.json'):
                continue
            off1, off2, part, flags, size_disk, uncomp = _struct.unpack_from('<IHBBII', toc, o+256)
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
    char = ''
    if 'meta.lsf' in out:
        cjk = bki.cjk_strings(out['meta.lsf'])
        char = cjk[0] if cjk else ''
    level = ''
    if 'SaveInfo.json' in out:
        try:
            level = json.loads(out['SaveInfo.json']).get('Current Level', '')
        except Exception:
            pass
    return char, level


import time as _time

_analyze_cache = {}  # Path -> ((mtime_ns, size), (md5, info, mtime))
_gr_cached, _gr_when = False, 0.0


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


def game_running_cached():
    """pgrep result cached for 2 seconds, avoiding a fork every frame"""
    global _gr_cached, _gr_when
    now = _time.time()
    if now - _gr_when > 2.0:
        _gr_cached = bk.game_running()
        _gr_when = now
    return _gr_cached


def live_info():
    saves = bk.honour_saves()
    if not saves:
        return None
    f = saves[0] / 'HonourMode.lsv'
    if not f.exists():
        return None
    md5, (char, level), mtime = analyze(f)
    return dict(char=char, level=level, mtime=mtime,
                size=f.stat().st_size, md5=md5)


def fmt_when(ts):
    """Readable timestamp: 今天/昨天/前天 HH:MM[:SS], older ones MM月DD日"""
    t = datetime.fromtimestamp(ts)
    now = datetime.now()
    d = (now.date() - t.date()).days
    if d == 0:
        return f'今天 {t:%H:%M:%S}'
    if d == 1:
        return f'昨天 {t:%H:%M}'
    if d == 2:
        return f'前天 {t:%H:%M}'
    if t.year == now.year:
        return f'{t:%m月%d日 %H:%M}'
    return f'{t:%Y年%m月%d日}'


# ---------- Data ----------

def load_state():
    """Return (saves, rows, live_md5)
    rows: [(save_name, snap_path)] in ascending time order"""
    saves = bk.honour_saves()
    live_md5 = {}
    for s in saves:
        f = s / 'HonourMode.lsv'
        if f.exists():
            live_md5[s.name] = hashlib.md5(f.read_bytes()).hexdigest()
    rows = []
    for s in saves:
        rows += [(s.name, p) for p in bk.snapshots_for(s.name)]
    return saves, rows, live_md5


def snap_md5(snap):
    f = snap / 'HonourMode.lsv'
    return hashlib.md5(f.read_bytes()).hexdigest() if f.exists() else None


def fmt_stamp(name):
    try:
        return datetime.strptime(name, '%Y%m%d-%H%M%S').strftime('%m-%d %H:%M:%S')
    except ValueError:
        return name


# ---------- Drawing ----------

def setup(scr):
    curses.curs_set(0)
    scr.keypad(True)
    scr.timeout(-1)
    if curses.has_colors():
        curses.start_color()
        try:
            curses.use_default_colors()  # allow -1 as the background color
        except curses.error:
            pass
        curses.init_pair(1, curses.COLOR_CYAN, -1)    # title
        curses.init_pair(2, curses.COLOR_YELLOW, -1)  # highlight/selected
        curses.init_pair(3, curses.COLOR_GREEN, -1)   # success
        curses.init_pair(4, curses.COLOR_RED, -1)     # warning
        curses.init_pair(5, curses.COLOR_BLACK, curses.COLOR_YELLOW)  # selected, inverted


def draw_header(scr, live, nrows):
    h, w = scr.getmaxyx()
    scr.addstr(0, 0, 'BG3 荣誉模式存档备份'[:w-1], curses.color_pair(1) | curses.A_BOLD)
    if live:
        loc = level_zh(live['level'])
        line = f"主控: {live['char'] or '?'}    地点: {loc or '?'}"
        try:
            scr.addstr(1, 0, line[:w-1])
        except curses.error:
            pass
        run = game_running_cached()
        line = (f"游戏: {'运行中(恢复需先退出)' if run else '未运行'}    "
                f"存档写入: {fmt_when(live['mtime'])} ({live['size']/1e6:.1f}MB)")
        try:
            scr.addstr(2, 0, line[:w-1],
                       curses.color_pair(4) if run else curses.color_pair(3))
        except curses.error:
            pass
        top = 4
    else:
        scr.addstr(1, 0, '未找到荣誉模式存档(*__HonourMode)'[:w-1], curses.color_pair(4))
        top = 3
    if nrows:
        total = sum(f.stat().st_size for _, p in nrows
                    for f in p.rglob('*') if f.is_file())
        scr.addstr(top - 0, 0, f'备份: {len(nrows)} 份, 共 {total/1e6:.0f}MB '
                     f'(保留上限 {bk.KEEP})'[:w-1])
    return top + 2


def show_logs(scr, title):
    """Block while displaying the _logs result; any key continues"""
    scr.erase()
    h, w = scr.getmaxyx()
    scr.addstr(0, 0, title[:w-1], curses.color_pair(1) | curses.A_BOLD)
    for i, msg in enumerate(_logs[:h-4], 1):
        color = curses.color_pair(3) if '✅' in msg else (
            curses.color_pair(4) if ('⚠' in msg or '✋' in msg) else 0)
        try:
            scr.addstr(i, 0, msg[:w-1], color)
        except curses.error:
            pass
    scr.addstr(h-1, 0, '按任意键继续…'[:w-1], curses.A_DIM)
    scr.refresh()
    scr.getch()


def confirm(scr, text):
    """Centered confirmation box, returns True/False"""
    h, w = scr.getmaxyx()
    lines = text.split('\n')
    bh, bw = len(lines) + 4, max(len(x) for x in lines) + 8
    win = curses.newwin(bh, bw, max(0, (h-bh)//2), max(0, (w-bw)//2))
    win.erase()
    win.box()
    for i, ln in enumerate(lines):
        win.addstr(i+1, 2, ln[:bw-3])
    win.addstr(bh-2, 2, '[Enter] 确认    [其他键] 取消'[:bw-3], curses.A_DIM)
    win.refresh()
    key = win.getch()
    del win
    return key in (curses.KEY_ENTER, 10, 13)


def busy(scr, text):
    scr.erase()
    scr.addstr(0, 0, text, curses.color_pair(2))
    scr.refresh()


# ---------- Views ----------

MENU = ['查看 / 恢复备份', '立即备份', '刷新状态', '退出']


def main_view(scr):
    sel = 0
    while True:
        scr.erase()
        saves, rows, _ = load_state()
        top = draw_header(scr, live_info(), rows)
        for i, item in enumerate(MENU):
            attr = curses.color_pair(5) | curses.A_BOLD if i == sel else 0
            try:
                scr.addstr(top + 1 + i, 2, f' {item} '[:scr.getmaxyx()[1]-3], attr)
            except curses.error:
                pass
        h, w = scr.getmaxyx()
        scr.addstr(h-1, 0, '↑/↓ 移动  Enter 选择  q 退出'[:w-1], curses.A_DIM)
        scr.refresh()
        key = scr.getch()
        if key in (ord('q'), 27):
            return
        elif key in (curses.KEY_UP, ord('k')) and sel > 0:
            sel -= 1
        elif key in (curses.KEY_DOWN, ord('j')) and sel < len(MENU) - 1:
            sel += 1
        elif key in (curses.KEY_ENTER, 10, 13):
            if sel == 0:
                list_view(scr)
            elif sel == 1:
                do_backup(scr)
            # sel==2 refresh: the top of the loop reloads automatically
            elif sel == 3:
                return
        elif key == curses.KEY_RESIZE:
            pass


def list_view(scr):
    sel = 0
    while True:
        saves, rows, _ = load_state()
        live = live_info()
        scr.erase()
        top = draw_header(scr, live, rows)
        h, w = scr.getmaxyx()
        view = h - top - 2  # visible rows
        if not rows:
            scr.addstr(top, 0, '(没有备份)', curses.color_pair(4))
        off = max(0, min(sel - view // 2, len(rows) - view)) if rows else 0
        # Single pass: each row's data is computed once (analyze has a per-file cache)
        live_md5 = live['md5'] if live else None
        rowdata, last_match = [], -1
        for i, (name, snap) in enumerate(rows):
            f = snap / 'HonourMode.lsv'
            if f.exists():
                md5, (char, level), mtime = analyze(f)
                when = fmt_when(mtime)
            else:
                md5, (char, level), mtime = None, ('', ''), None
                when = fmt_stamp(snap.name)
            total = sum(x.stat().st_size for x in snap.rglob('*') if x.is_file()) / 1e6
            if md5 == live_md5:
                last_match = i
            rowdata.append((when, ' '.join(x for x in (char, level_zh(level)) if x),
                            total))
        for i in range(off, min(off + view, len(rows))):
            when, info, total = rowdata[i]
            cur = ' =当前' if i == last_match else ''
            label = f' [{i+1:>3}] {when} {info} {total:5.1f}MB{cur}'
            attr = curses.color_pair(5) | curses.A_BOLD if i == sel else 0
            if i == last_match and i != sel:
                attr = curses.color_pair(3)
            try:
                scr.addstr(top + i - off, 0, label[:w-1], attr)
            except curses.error:
                pass
        scr.addstr(h-1, 0, '↑/↓ 选  Enter 恢复  d 删除  b 备份  r 刷新  q 返回'[:w-1], curses.A_DIM)
        scr.refresh()
        key = scr.getch()
        if key in (ord('q'), 27):
            return
        elif key in (curses.KEY_UP, ord('k')) and sel > 0:
            sel -= 1
        elif key in (curses.KEY_DOWN, ord('j')) and sel < len(rows) - 1:
            sel += 1
        elif key in (curses.KEY_ENTER, 10, 13) and rows:
            do_restore(scr, rows[sel])
        elif key == ord('d') and rows:
            name, snap = rows[sel]
            if confirm(scr, f'删除备份 {snap.name} ?\n(不可恢复)'):
                shutil.rmtree(snap, ignore_errors=True)
                rows = [r for r in rows if r[1] != snap]
                sel = min(sel, len(rows) - 1)
        elif key == ord('b'):
            do_backup(scr)
        elif key == ord('r') or key == curses.KEY_RESIZE:
            pass
        elif rows and ord('1') <= key <= ord('9'):
            n = key - ord('0')
            if 1 <= n <= len(rows):
                sel = n - 1


def do_backup(scr):
    busy(scr, '正在备份(等待存档稳定)…')
    _logs.clear()
    bk.cmd_backup(Namespace())
    show_logs(scr, '备份结果')


def do_restore(scr, row):
    name, snap = row
    idx = [i for i, p in enumerate(bk.snapshots_for(name), 1) if p == snap]
    if not idx:
        return
    if not confirm(scr, f'恢复备份 {snap.name} ?\n当前存档会移入回收站(_replaced)'):
        return
    busy(scr, '正在恢复(校验md5)…')
    _logs.clear()
    bk.cmd_restore(Namespace(id=None, num=idx[0], dry_run=False))
    show_logs(scr, '恢复结果')


# ---------- Entry point ----------

def main():
    locale.setlocale(locale.LC_ALL, '')
    try:
        curses.wrapper(setup_and_run)
    except KeyboardInterrupt:
        pass


def setup_and_run(scr):
    setup(scr)
    main_view(scr)


if __name__ == '__main__':
    main()
