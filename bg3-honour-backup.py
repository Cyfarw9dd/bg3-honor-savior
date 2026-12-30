#!/usr/bin/env python3
"""BG3 荣誉模式存档备份工具

用法:
  bg3-honour-backup.py status                # 查看存档与备份状态
  bg3-honour-backup.py backup                # 手动立即备份一次
  bg3-honour-backup.py watch [-i 秒]         # 守护模式: 监控存档变化, 稳定后自动快照
  bg3-honour-backup.py list                  # 列出所有备份
  bg3-honour-backup.py restore [N] [--id N] [--save 存档名] [--dry-run]   # 恢复备份(需游戏已退出)
  bg3-honour-backup.py prune                 # 立即执行轮转清理
  bg3-honour-backup.py delete --id N         # 删除指定备份

设计要点:
  - 只处理 Story/*__HonourMode 文件夹(荣誉模式存档)
  - 快照前等待文件"稳定"(1.5s 内大小+mtime 不变), 避免复制到半写的存档
  - 快照先写入 .tmp 再原子改名, 断电/中断不会留下坏备份
  - 快照前比对 HonourMode.lsv 的 md5, 与该存档最近一份备份相同则不新建(只刷新截图)
  - watch 模式下发现存档消失(团灭删档)或自动快照失败时发系统通知(notify-send)
"""
import argparse
import json
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

SAVES_DIR = Path(
    "/home/tallneck/.local/share/Steam/steamapps/compatdata/1086940/"
    "pfx/drive_c/users/steamuser/AppData/Local/Larian Studios/"
    "Baldur's Gate 3/PlayerProfiles/Public/Savegames/Story"
)
BACKUP_ROOT = Path.home() / "backups/bg3-honour"
KEEP = 50
STABLE_SECONDS = 1.5
GAME_PATTERNS = ("bg3.exe", "bg3_dx11.exe", "LariLauncher.exe")


def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def honour_saves() -> list[Path]:
    if not SAVES_DIR.is_dir():
        return []
    return sorted(p for p in SAVES_DIR.iterdir() if p.is_dir() and p.name.endswith("__HonourMode"))


def folder_signature(save_dir: Path) -> tuple[int, float]:
    """(总大小, 最新mtime) — 用于判断存档是否在变化"""
    size, mtime = 0, 0.0
    for f in save_dir.rglob("*"):
        if f.is_file():
            size += f.stat().st_size
            mtime = max(mtime, f.stat().st_mtime)
    return size, mtime


def wait_stable(save_dir: Path, timeout: float = 30.0) -> bool:
    """等待存档停止写入; 返回是否已稳定"""
    sig = folder_signature(save_dir)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(STABLE_SECONDS)
        if folder_signature(save_dir) == sig:
            return True
        sig = folder_signature(save_dir)
    return False


def game_running() -> bool:
    out = subprocess.run(["pgrep", "-af", "|".join(GAME_PATTERNS)],
                         capture_output=True, text=True).stdout
    return any(p and "pgrep" not in p for p in out.splitlines())


def notify(title: str, body: str) -> bool:
    """系统通知(notify-send → freedesktop Notifications, Plasma 原生弹窗)。
    critical 级别在 Plasma 下常驻直到用户处理; 没装 notify-send 或没有图形会话时返回 False"""
    exe = shutil.which("notify-send")
    if not exe:
        return False
    try:
        subprocess.run([exe, "-u", "critical", "-a", "BG3 荣誉救星", "-i", "dialog-warning",
                        title, body], capture_output=True, timeout=5)
        return True
    except Exception:
        return False


def file_md5(path: Path) -> str | None:
    """文件 md5; 文件不存在返回 None"""
    import hashlib
    return hashlib.md5(path.read_bytes()).hexdigest() if path.exists() else None


def snapshot(save_dir: Path, reason: str) -> Path | None:
    """把存档文件夹快照到备份区, 返回快照目录"""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = BACKUP_ROOT / save_dir.name / stamp
    tmp = dest.with_suffix(".tmp")
    if dest.exists():
        log(f"跳过: {dest.name} 已存在")
        return dest
    if not wait_stable(save_dir):
        log(f"警告: {save_dir.name} 持续写入超时, 放弃本次快照")
        return None
    # 内容去重: 现场存档与最近一份备份相同时不新建快照, 只把截图换成最新的
    snaps = snapshots_for(save_dir.name)
    live_lsv, live_webp = save_dir / "HonourMode.lsv", save_dir / "HonourMode.WebP"
    if snaps and live_lsv.exists():
        latest = snaps[-1]
        if file_md5(live_lsv) == file_md5(latest / "HonourMode.lsv"):
            thumb = latest / "HonourMode.WebP"
            if live_webp.exists() and (not thumb.exists() or
                                       thumb.read_bytes() != live_webp.read_bytes()):
                tmp_thumb = thumb.with_suffix(".WebP.tmp")
                shutil.copy2(live_webp, tmp_thumb)
                tmp_thumb.replace(thumb)
                log(f"跳过: 存档内容与最近备份 {latest.name} 相同, 只更新了截图")
            else:
                log(f"跳过: 存档内容与最近备份 {latest.name} 相同, 未重复创建")
            return latest
    BACKUP_ROOT.mkdir(parents=True, exist_ok=True)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(save_dir, tmp)
    tmp.rename(dest)
    size_mb = sum(f.stat().st_size for f in dest.rglob("*") if f.is_file()) / 1e6
    log(f"已备份({reason}): {dest.name} ({size_mb:.1f}MB)")
    prune(save_dir.name)
    return dest


def snapshots_for(save_name: str) -> list[Path]:
    d = BACKUP_ROOT / save_name
    if not d.is_dir():
        return []
    return sorted(p for p in d.iterdir() if p.is_dir() and not p.name.endswith(".tmp"))


def backup_save_names() -> list[str]:
    """备份区里的存档名(按名排序); _ 开头的是附属目录(_replaced 等)不是快照, 排除"""
    if not BACKUP_ROOT.is_dir():
        return []
    return sorted(d.name for d in BACKUP_ROOT.iterdir()
                  if d.is_dir() and not d.name.startswith("_"))


def save_label(save_name: str) -> str:
    """存档的可读名: GUI 写在备份区 _labels.json 里的主控角色名, 没有就用存档名前 8 位"""
    try:
        label = json.loads((BACKUP_ROOT / "_labels.json").read_text(encoding="utf-8")).get(save_name)
        if label:
            return label
    except Exception:
        pass
    return save_name[:8]


def prune(save_name: str) -> int:
    """按时间保留最新 KEEP 份, 返回删除数量"""
    snaps = snapshots_for(save_name)
    victims = snaps[:-KEEP] if len(snaps) > KEEP else []
    for v in victims:
        shutil.rmtree(v)
    if victims:
        log(f"轮转: 删除 {len(victims)} 份旧备份 (保留 {len(snaps) - len(victims)})")
    return len(victims)


def cmd_backup(args):
    saves = honour_saves()
    only = getattr(args, "save", None)  # GUI 选了某一局时只备份它; 不指定则备份全部
    if only:
        saves = [s for s in saves if s.name == only]
        if not saves:
            log(f"未找到荣誉模式存档 {only}")
            return 1
    if not saves:
        log("未找到荣誉模式存档(*__HonourMode)")
        return 1
    for s in saves:
        snapshot(s, "手动")
    return 0


def cmd_watch(args):
    log(f"守护模式启动: 监控 {SAVES_DIR} (每 {args.interval}s 检查, 保留 {KEEP} 份)")
    last_sig: dict[str, tuple[int, float]] = {}
    existed: set[str] = set()
    while True:
        try:
            saves = honour_saves()
            names = {s.name for s in saves}
            for name in existed - names:
                snaps = snapshots_for(name)
                latest = snaps[-1].name if snaps else "无"
                log(f"⚠⚠⚠ 存档 {name} 已消失(团灭删档或手动删除)! "
                    f"最近备份: {latest} — 用 restore 命令恢复")
                label = save_label(name)
                if not notify(f"{label} 的荣誉存档已消失",
                             f"最近备份: {latest}。团灭或手动删除都会这样; "
                              f"退出游戏后打开「荣誉救星」即可恢复。"):
                    log("提示: 未安装 notify-send, 无法发系统通知")
            existed = names
            for s in saves:
                sig = folder_signature(s)
                if s.name in last_sig and sig != last_sig[s.name]:
                    if snapshot(s, "自动") is None:
                        notify(f"{save_label(s.name)} 的自动备份失败",
                              f"存档 {s.name} 持续写入超过 30 秒, 本次快照已放弃; "
                               f"下一轮检测到变化会再试。")
                last_sig[s.name] = sig
        except FileNotFoundError:
            pass
        time.sleep(args.interval)


def cmd_list(args):
    import hashlib
    saves = honour_saves()
    live_md5 = {}
    for s in saves:
        f = s / 'HonourMode.lsv'
        if f.exists():
            live_md5[s.name] = hashlib.md5(f.read_bytes()).hexdigest()
    save_names = [s.name for s in saves] or backup_save_names()
    if not save_names:
        print("没有存档也没有备份")
        return 1
    for name in save_names:
        snaps = snapshots_for(name)
        print(f"\n{name} — {len(snaps)} 份备份")
        for i, p in enumerate(snaps, 1):
            f = p / 'HonourMode.lsv'
            tag = ''
            if name in live_md5 and f.exists() and \
                    hashlib.md5(f.read_bytes()).hexdigest() == live_md5[name]:
                tag = '  (=当前存档内容)'
            total = sum(x.stat().st_size for x in p.rglob("*") if x.is_file()) / 1e6
            print(f"  [{i:>3}] {p.name}  {total:6.1f}MB{tag}")
    return 0


def cmd_restore(args):
    saves = honour_saves()
    chosen = getattr(args, "save", None)
    if chosen:
        # GUI 把所选备份所属的存档名显式传进来; 指定了就写回它, 现场有没有这个存档都一样
        if chosen.startswith("_"):
            log(f"{chosen} 不是存档名(_ 开头的是备份区附属目录)")
            return 1
        target_name = chosen
    elif len(saves) == 1:
        target_name = saves[0].name
    elif saves:
        log(f"有多个荣誉模式存档({', '.join(s.name for s in saves)}), "
            f"请用 --save 指定要恢复到哪一个")
        return 1
    else:
        log("未找到荣誉模式存档文件夹(团灭后被删也正常), 将从备份重建")
        cands = backup_save_names()
        if not cands:
            log("备份区为空, 无从恢复")
            return 1
        if len(cands) > 1:
            log(f"备份区有多个存档({', '.join(cands)}), 请用 --save 指定要恢复到哪一个")
            return 1
        target_name = cands[0]
        log(f"存档不存在, 选用备份对应的存档名: {target_name}")
    snaps = snapshots_for(target_name)
    if not snaps:
        log(f"{target_name} 没有备份")
        return 1
    idx = args.id if args.id is not None else args.num
    if idx is None:
        idx = len(snaps)
    if not (1 <= idx <= len(snaps)):
        log(f"--id 超出范围 1..{len(snaps)}")
        return 1
    chosen = snaps[idx - 1]
    dest = SAVES_DIR / target_name
    if args.dry_run:
        log(f"[dry-run] 将把 {chosen} 复制回 {dest}")
        return 0
    if game_running():
        log("✋ BG3 正在运行! 请先完全退出游戏再恢复, 否则会被游戏覆盖/缓存冲突")
        return 1
    if dest.exists():
        trash = BACKUP_ROOT / "_replaced" / f"{datetime.now():%Y%m%d-%H%M%S}"
        trash.mkdir(parents=True, exist_ok=True)
        shutil.move(str(dest), str(trash / dest.name))
        log(f"现有存档已移入回收站: {trash}")
    shutil.copytree(chosen, dest)
    import hashlib
    src_hash = hashlib.md5((chosen/'HonourMode.lsv').read_bytes()).hexdigest() if (chosen/'HonourMode.lsv').exists() else None
    dst_hash = hashlib.md5((dest/'HonourMode.lsv').read_bytes()).hexdigest() if (dest/'HonourMode.lsv').exists() else None
    if src_hash and src_hash == dst_hash:
        log(f"✅ 已恢复 {chosen.name} → {dest}")
        log(f"✅ md5 校验一致: {dst_hash[:12]}…")
    else:
        log(f"⚠️ 恢复后校验失败! src={src_hash} dst={dst_hash}, 请勿启动游戏, 联系排查")
        return 1
    log("启动游戏后若存档列表没刷新, 重启一次游戏")
    return 0


def cmd_delete(args):
    if args.id is None:
        log("delete 需要 --id")
        return 1
    for name in backup_save_names():
        snaps = snapshots_for(name)
        if 1 <= args.id <= len(snaps):
            shutil.rmtree(snaps[args.id - 1])
            log(f"已删除 {name}/{snaps[args.id - 1].name}")
            return 0
    log(f"--id {args.id} 未找到")
    return 1


def cmd_status(args):
    saves = honour_saves()
    print(f"游戏进程: {'运行中 🎮' if game_running() else '未运行'}")
    if not saves:
        print("未找到荣誉模式存档")
    else:
        for s in saves:
            size, mtime = folder_signature(s)
            t = datetime.fromtimestamp(mtime)
            print(f"存档: {s.name}")
            print(f"  最后写入: {t:%Y-%m-%d %H:%M:%S}  ({size/1e6:.1f}MB)")
    total = 0
    for d in (BACKUP_ROOT.glob("*__HonourMode")) if BACKUP_ROOT.is_dir() else []:
        snaps = snapshots_for(d.name)
        total += sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
        if snaps:
            print(f"备份: {d.name} — {len(snaps)} 份, 最新 {snaps[-1].name}")
    print(f"备份总占用: {total/1e6:.1f}MB (保留上限 {KEEP} 份/存档)")
    return 0


def main():
    ap = argparse.ArgumentParser(description="BG3 荣誉模式存档备份工具")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("backup", help="手动立即备份")
    b.add_argument('--save', metavar='存档名', default=None, help='只备份这一个存档(默认全部)')
    w = sub.add_parser("watch", help="守护模式, 自动备份")
    w.add_argument("-i", "--interval", type=int, default=5, help="轮询间隔秒数(默认5)")
    sub.add_parser("list", help="列出备份")
    r = sub.add_parser("restore", help="恢复备份(游戏需退出)")
    r.add_argument('num', type=int, nargs='?', default=None,
                   help='备份编号(见list), 不带编号恢复最新')
    r.add_argument('--id', type=int, default=None, help='同上, --id 3 等价于 3')
    r.add_argument('--save', metavar='存档名', default=None,
                   help='写回哪个存档文件夹(*__HonourMode); 不指定时现场或备份区只有一个存档才自动选')
    r.add_argument('--dry-run', action='store_true', help='只演示不实际执行')
    sub.add_parser("prune", help="清理超额旧备份")
    d = sub.add_parser("delete", help="删除指定备份")
    d.add_argument("--id", type=int, default=None)
    sub.add_parser("status", help="当前状态")
    args = ap.parse_args()
    cmds = {"backup": cmd_backup, "watch": cmd_watch, "list": cmd_list,
            "restore": cmd_restore, "prune": lambda a: sum(prune(d.name) for d in
                BACKUP_ROOT.glob("*__HonourMode")) or print("无需清理") or 0,
            "delete": cmd_delete, "status": cmd_status}
    sys.exit(cmds[args.cmd](args))


if __name__ == "__main__":
    main()
