#!/usr/bin/env python3
"""BG3 荣誉模式存档备份工具

用法:
  bg3-honour-backup.py status                # 查看存档与备份状态
  bg3-honour-backup.py honour                # 每一局的荣誉模式状态(存档内标记 + 档案禁用列表, 只读)
  bg3-honour-backup.py backup                # 手动立即备份一次
  bg3-honour-backup.py watch [-i 秒]         # 守护模式: 监控存档变化, 稳定后自动快照
  bg3-honour-backup.py list                  # 列出所有备份
  bg3-honour-backup.py restore [N] [--id N] [--save 存档名] [--dry-run]   # 恢复备份(需游戏已退出)
  bg3-honour-backup.py prune                 # 立即执行轮转清理
  bg3-honour-backup.py delete --id N         # 删除指定备份

设计要点:
  - 只处理 Story/*__HonourMode 文件夹(荣誉模式存档)
  - 现场存档永远不被原地写入; 唯一的移除是同文件系统内的 rename 进 _replaced/ 回收站
  - 快照前等待文件"稳定"(1.5s 内大小+mtime 不变), 复制后再核对签名并做 LSPK 结构校验, 不过就丢弃
  - 每份快照带 _manifest.json(逐文件 md5); 落地前 fsync, 再原子改名
  - 恢复: 先校验备份 → 复制到 _staging 并逐文件核对 → 原子交换(renameat2) → 复核; 失败自动回滚;
    全程写 _journal/, 断电/被杀后由守护或 GUI 启动时自动完成或回滚
  - 快照前比对 HonourMode.lsv 的 md5, 与该存档最近一份备份相同则不新建(只刷新截图)
  - watch 模式下发现存档消失(团灭删档)或自动快照失败时发系统通知(notify-send)
  - 荣誉模式被关闭(存档内 DisabledSingleSave 为真, 或档案 profile8.lsf 列进 DisabledSingleSaveSessions)只通知一次
  - 存档目录: 环境变量 BG3_SAVES_DIR > Steam 库清单 libraryfolders.vdf 里装着 1086940 的库 > 默认库 ~/.local/share/Steam
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path


def _saves_dir(env: str | None = None, vdf: Path | None = None, home: Path | None = None) -> Path:
    """存档目录 Story/: 环境变量 BG3_SAVES_DIR > 装着 1086940 的 Steam 库 > 默认库.

    Proton 前缀 compatdata/1086940 跟着游戏所在的库走, 所以先读 libraryfolders.vdf, 不假定默认库.
    参数只是给测试替换用的, 平时不传"""
    if env is None:
        env = os.environ.get("BG3_SAVES_DIR")
    if env:
        return Path(env)
    if home is None:
        home = Path.home()
    rel = Path("steamapps/compatdata/1086940/pfx/drive_c/users/steamuser/AppData/Local/Larian Studios/"
               "Baldur's Gate 3/PlayerProfiles/Public/Savegames/Story")
    if vdf is None:
        vdf = home / ".local/share/Steam/steamapps/libraryfolders.vdf"
    try:
        text = vdf.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    # 每个库一段: "path" "…" { … "apps" { "appid" "大小" … } … }; 取装了 1086940 的第一个库
    for m in re.finditer(r'"path"\s+"([^"]+)"(.*?)(?="path"\s+"|\Z)', text, re.S):
        if re.search(r'"1086940"\s+"', m.group(2)):
            return Path(m.group(1).replace("\\\\", "\\")) / rel
    return home / ".local/share/Steam" / rel


SAVES_DIR = _saves_dir()
BACKUP_ROOT = Path.home() / "backups/bg3-honour"
PROFILE8 = SAVES_DIR.parent.parent / "profile8.lsf"  # 玩家档案: 荣誉模式被关闭的 session 记在它的 DisabledSingleSaveSessions 里
ZERO_GUID = "00000000-0000-0000-0000-000000000000"
KEEP = 50
STABLE_SECONDS = 1.5
GAME_PATTERNS = ("bg3.exe", "bg3_dx11.exe", "bg3_vulkan.exe", "LariLauncher.exe", "Baldurs Gate 3/Bin/")  # 最后一条按安装路径兜底, exe 改名也认得


def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def _log_once(counter: dict, key: str, msg: str) -> int:
    """同一问题第一次记日志, 之后每 50 次记一次, 不刷屏; 返回这是第几次(调用方据此决定要不要通知)"""
    n = counter.get(key, 0) + 1
    counter[key] = n
    if n == 1 or n % 50 == 0:
        log(msg + ("" if n == 1 else f" (已连续 {n} 次)"))
    return n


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


def notify(title: str, body: str, urgency: str = "critical") -> bool:
    """系统通知(notify-send → freedesktop Notifications, Plasma 原生弹窗).
    critical 常驻直到用户处理, 只留给"存档消失/恢复失败/需人工处理"; 瞬态失败用 normal.
    没装 notify-send、没有图形会话或调用失败时返回 False"""
    exe = shutil.which("notify-send")
    if not exe:
        return False
    try:
        r = subprocess.run([exe, "-u", urgency, "-a", "BG3 荣誉救星", "-i", "dialog-warning",
                            title, body], capture_output=True, timeout=5)
        return r.returncode == 0
    except Exception:
        return False


def require_user() -> bool:
    """写操作前调用: root 会在游戏存档目录与备份区留下 root 属主文件, 游戏和守护都写不了"""
    if os.geteuid() == 0:
        log("拒绝: 不要以 root 运行, 会在游戏存档目录和备份区留下 root 文件")
        return False
    return True


def file_md5(path: Path) -> str | None:
    """文件 md5; 文件不存在返回 None"""
    import hashlib
    return hashlib.md5(path.read_bytes()).hexdigest() if path.exists() else None


def fsync_path(path: Path, is_dir=False) -> None:
    """把一个文件(或目录)已写的数据刷到磁盘; rename 之前不做这步, 断电后可能得到零长度文件"""
    fd = os.open(path, os.O_RDONLY | (os.O_DIRECTORY if is_dir else 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def fsync_tree(root: Path) -> None:
    for f in root.rglob("*"):
        if f.is_file():
            fsync_path(f)
    for f in sorted(root.rglob("*"), reverse=True):  # 子目录也要: 目录项的持久化不随文件 fsync
        if f.is_dir():
            fsync_path(f, True)
    fsync_path(root, True)


def write_json(path: Path, obj) -> None:
    """原子写 JSON: 先写 .tmp 并 fsync, 再 rename 覆盖; 中断只会留下 .tmp, 不会留下半截 JSON"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    fsync_path(tmp)
    tmp.replace(path)
    fsync_path(path.parent, True)


def folder_manifest(root: Path) -> dict:
    """{相对路径: [大小, md5]}; 只跳过快照根目录的 _manifest.json 与 *.tmp 残留(存档内容里以 _ 开头的文件照算)"""
    out = {}
    for f in sorted(root.rglob("*")):
        if f.is_file() and not (f.parent == root and (f.name == "_manifest.json" or f.name.endswith(".tmp"))):
            out[str(f.relative_to(root))] = [f.stat().st_size, file_md5(f)]
    return out


def verify_tree(root: Path, manifest: dict) -> str | None:
    """目录内容与清单逐一比对(文件集合 + 大小 + md5); 一致返回 None, 否则返回差异说明"""
    actual = folder_manifest(root)
    if actual == manifest:
        return None
    missing = sorted(set(manifest) - set(actual))
    extra = sorted(set(actual) - set(manifest))
    changed = sorted(k for k in set(actual) & set(manifest) if actual[k] != manifest[k])
    return f"缺 {missing} 多 {extra} 内容变了 {changed}"


_VERIFY_LSV = None
_LSV_CHECK_UNAVAILABLE = False  # 解包器没加载上时为 True: verify 会标注"未做结构校验"
_INSPECTOR = None


def inspector():
    """延迟加载解包器模块(解析逻辑归 bg3-save-inspect.py); 加载不了返回 None, 调用方降级"""
    global _INSPECTOR, _LSV_CHECK_UNAVAILABLE
    if _INSPECTOR is None:
        try:
            import importlib.util as importutil
            spec = importutil.spec_from_file_location("bki", Path(__file__).resolve().with_name("bg3-save-inspect.py"))
            mod = importutil.module_from_spec(spec)
            spec.loader.exec_module(mod)
            if not callable(getattr(mod, "verify_lsv", None)):
                raise ValueError("解包器缺少 verify_lsv")
            _INSPECTOR = mod
        except Exception as e:
            log(f"提示: 无法加载解包器, 结构校验与荣誉状态读取都跳过({e})")
            globals()["_LSV_CHECK_UNAVAILABLE"] = True
            _INSPECTOR = False
    return _INSPECTOR or None


_VERIFY_LSV = None  # 结构校验函数: 测试可注入(设为可调用对象); 默认从解包器取 verify_lsv


def lsv_error(path: Path) -> str | None:
    """.lsv 结构校验(解析逻辑归 bg3-save-inspect.py); 返回 None 表示通过.
    解包器加载不了时跳过该项(返回 None), 不因此拒绝正常快照"""
    global _VERIFY_LSV
    if _VERIFY_LSV is None:
        mod = inspector()
        if mod is None:
            return None
        _VERIFY_LSV = mod.verify_lsv
    try:
        return _VERIFY_LSV(path)
    except Exception as e:  # 校验器自己的 bug 不能炸掉快照
        return f"校验异常: {e!r}"


def profile_disabled_sessions() -> list[str]:
    """档案 profile8.lsf 的 DisabledSingleSaveSessions: 已关闭荣誉模式的 session GUID(小写); 读不到返回 []"""
    mod = inspector()
    if mod is None or not PROFILE8.exists():
        return []
    try:
        return mod.profile_disabled_sessions(PROFILE8.read_bytes())
    except Exception as e:
        _log_once(_PROFILE_ERRORS, "profile", f"提示: 读取档案失败({e})")
        return []


_PROFILE_ERRORS: dict[str, int] = {}


def save_honour_off(lsv: Path) -> dict:
    """存档内的荣誉模式状态(只读 .lsv 里的 meta.lsf): {leader, session, single_save_disabled, dishonor, off}
    off = DisabledSingleSave 为真 或 DishonorDifficultySelection 不是零 GUID; 读不到返回 {}"""
    mod = inspector()
    if mod is None or not lsv.exists():
        return {}
    try:
        state = mod.save_honour_state(mod.peek_entries(lsv.read_bytes(), {"meta.lsf"})["meta.lsf"])
        state["off"] = bool(state.get("single_save_disabled")) or state.get("dishonor") not in (None, "", ZERO_GUID)
        return state
    except Exception as e:
        _log_once(_PROFILE_ERRORS, "meta", f"提示: 读取存档荣誉状态失败({e})")
        return {}


def _warn_honour_off(save_name: str, why: str) -> None:
    log(f"⚠ 荣誉模式已关闭: {save_name} — {why}")
    notify(f"{save_label(save_name)} 的荣誉模式已被关闭",
           f"{why}。多半是团灭后选了「以自定义模式继续」。退出游戏后打开「荣誉救星」恢复团灭前的快照; "
           f"存档侧标记会随之还原, 档案侧的标记需另行处理(复活功能未实现)。")


def exchange_dirs(a: Path, b: Path) -> bool:
    """renameat2(RENAME_EXCHANGE): 原子交换两个目录, 任何时刻两个路径上都各有完整目录.
    内核或文件系统不支持时返回 False, 调用方退化为两次 rename"""
    import ctypes
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        fn = libc.renameat2
    except (OSError, AttributeError):
        return False
    fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    fn.restype = ctypes.c_int
    AT_FDCWD, RENAME_EXCHANGE = -100, 2
    return fn(AT_FDCWD, str(a).encode(), AT_FDCWD, str(b).encode(), RENAME_EXCHANGE) == 0


_FAULT = {"at": None}  # 测试用: 设成某个检查点名, 走到那里就抛错, 模拟断电/被杀


def _fault(point: str) -> None:
    if _FAULT["at"] == point:
        _FAULT["at"] = None
        raise _Crash(f"注入故障: {point}")


def _valid_or_none(snap: Path, logger=log) -> Path | None:
    """已存在的同名快照: 完好就返回它, 否则记一条日志返回 None(不把坏快照当结果)"""
    problem = verify_snapshot(snap)
    if problem is not None:
        logger(f"警告: 已存在的快照 {snap.name} 校验不过({problem}), 不当作本次结果")
        return None
    logger(f"跳过: {snap.name} 已由另一进程备份")
    return snap


def _refresh_manifest(snap: Path, thumb_updated=False) -> None:
    """重写快照的 _manifest.json(去重替换截图后调用); 保留原 created, 记录 thumb_updated"""
    p = snap / "_manifest.json"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("清单不是对象")
    except Exception:
        data = {"created": datetime.now().isoformat(timespec="seconds")}
    data["files"] = folder_manifest(snap)
    if thumb_updated:
        data["thumb_updated"] = datetime.now().isoformat(timespec="seconds")
    write_json(p, data)
    fsync_path(snap, True)


def snapshot(save_dir: Path, reason: str) -> Path | None:
    """把存档文件夹快照到备份区, 返回快照目录; 任何一步不过都返回 None 且不留残骸.
    等稳定 → 去重 → 复制到 .tmp → 结构校验 + 复制期间未再写入 → 写清单 → fsync → 原子改名"""
    if not require_user():
        return None
    t = datetime.now()
    dest = BACKUP_ROOT / save_dir.name / t.strftime("%Y%m%d-%H%M%S")
    for _ in range(60):  # 同一秒已有快照(GUI 与守护撞车)就顺延一秒, 不把旧快照当结果返回
        if not dest.exists():
            break
        t += timedelta(seconds=1)
        dest = BACKUP_ROOT / save_dir.name / t.strftime("%Y%m%d-%H%M%S")
    else:
        log(f"跳过: {save_dir.name} 一分钟内已有 60 份快照, 不再追加")
        return None
    tmp = dest.with_name(f"{dest.name}.{time.time_ns()}.tmp")  # 每次调用唯一, 并发/多进程不互删
    if not wait_stable(save_dir):
        log(f"警告: {save_dir.name} 持续写入超时, 放弃本次快照")
        return None
    sig = folder_signature(save_dir)  # 稳定后的签名; 复制期间再变说明游戏在写, 这份不能要
    # 内容去重: 现场存档与最近一份备份相同时不新建快照, 只把截图换成最新的
    snaps = snapshots_for(save_dir.name)
    live_lsv, live_webp = save_dir / "HonourMode.lsv", save_dir / "HonourMode.WebP"
    if snaps and live_lsv.exists():
        latest = snaps[-1]
        if file_md5(live_lsv) == file_md5(latest / "HonourMode.lsv"):
            thumb = latest / "HonourMode.WebP"
            if live_webp.exists() and (not thumb.exists() or
                                       thumb.read_bytes() != live_webp.read_bytes()):
                tmp_thumb = thumb.with_name("_thumb.tmp")  # _ 前缀: 中断残留不会被清单计入, 也会被 cleanup 清掉
                shutil.copy2(live_webp, tmp_thumb)
                fsync_path(tmp_thumb)
                tmp_thumb.replace(thumb)
                _refresh_manifest(latest, thumb_updated=True)  # 截图变了清单也要跟着变, 否则 verify/恢复预检会误判
                log(f"跳过: 存档内容与最近备份 {latest.name} 相同, 只更新了截图")
            else:
                log(f"跳过: 存档内容与最近备份 {latest.name} 相同, 未重复创建")
            return latest
    BACKUP_ROOT.mkdir(parents=True, exist_ok=True)
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copytree(save_dir, tmp)
    except FileNotFoundError:
        log(f"跳过: {save_dir.name} 在复制时消失(团灭删档)")
        shutil.rmtree(tmp, ignore_errors=True)
        return None
    except Exception as e:
        log(f"警告: 复制 {save_dir.name} 失败: {e}")
        shutil.rmtree(tmp, ignore_errors=True)
        return None
    lsv = tmp / "HonourMode.lsv"
    problem = lsv_error(lsv) if lsv.exists() else "缺少 HonourMode.lsv"
    if problem is None and folder_signature(save_dir) != sig:
        problem = "复制期间存档仍在写入"
    if problem is not None:
        log(f"警告: 快照校验不过({problem}), 已丢弃")
        shutil.rmtree(tmp, ignore_errors=True)
        return None
    try:
        write_json(tmp / "_manifest.json",
                   {"created": datetime.now().isoformat(timespec="seconds"), "files": folder_manifest(tmp)})
        fsync_tree(tmp)
        _fault("before_snapshot_rename")
        if not (tmp / "HonourMode.lsv").exists():  # 并发进程可能删过我们的 .tmp(老版本残留路径), 绝不能落地空壳
            raise FileNotFoundError("暂存目录里没有 HonourMode.lsv")
        if dest.exists():  # 另一进程(GUI/守护)同一秒先落地了: 它有效就算数, 我们的丢弃
            shutil.rmtree(tmp, ignore_errors=True)
            return _valid_or_none(dest, log)
        try:
            tmp.rename(dest)
        except OSError:
            if dest.exists():
                shutil.rmtree(tmp, ignore_errors=True)
                return _valid_or_none(dest, log)
            raise
        fsync_path(dest.parent, True)
    except Exception as e:
        log(f"警告: 落地快照失败: {e}")
        shutil.rmtree(tmp, ignore_errors=True)
        return None
    size_mb = sum(f.stat().st_size for f in dest.rglob("*") if f.is_file()) / 1e6
    log(f"已备份({reason}): {dest.name} ({size_mb:.1f}MB)")
    prune(save_dir.name, protect=dest.name)
    return dest


def snapshots_for(save_name: str) -> list[Path]:
    d = BACKUP_ROOT / save_name
    if not d.is_dir():
        return []
    return sorted(p for p in d.iterdir()
                  if p.is_dir() and not p.name.endswith(".tmp") and not p.name.startswith("_"))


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


def prune(save_name: str, protect: str | None = None) -> int:
    """按时间保留最新 KEEP 份, 返回删除数量; protect 是刚落地的快照名, 时钟回拨时也不会被当旧货删"""
    snaps = snapshots_for(save_name)
    victims = [p for p in snaps[:-KEEP] if p.name != protect] if len(snaps) > KEEP else []
    for v in victims:
        try:
            shutil.rmtree(v)
        except FileNotFoundError:
            pass  # 刚被 GUI 移进回收站, 不算失败
    if victims:
        log(f"轮转: 删除 {len(victims)} 份旧备份 (保留 {len(snaps) - len(victims)})")
    return len(victims)


def cleanup_stale_tmp() -> int:
    """清掉备份区里残留的半截产物, 只动修改时间超过 1 小时的; 返回清理数量.
    目标: *.tmp 目录与文件(含 _journal/、根目录)、_staging/*(未完结日志引用的除外)、没有 HonourMode.lsv 的
    空壳快照目录、7 天前已到终态的恢复日志. 守护启动时与每小时跑一次"""
    if not BACKUP_ROOT.is_dir() or not require_user():
        return 0
    n, cutoff = 0, time.time() - 3600
    active = set()
    for jp in (BACKUP_ROOT / "_journal").glob("*.json"):
        try:
            j = json.loads(jp.read_text(encoding="utf-8"))
            if j.get("phase") in ("done", "rolled_back", "aborted"):
                if jp.stat().st_mtime < time.time() - 7 * 86400:
                    jp.unlink()
                    n += 1
            else:
                active.add(jp.stem)
        except Exception:
            pass
    stale = list(BACKUP_ROOT.glob("*/*.tmp")) + list(BACKUP_ROOT.glob("*/*/*.tmp")) + list(BACKUP_ROOT.glob("*.tmp"))
    stale += list((BACKUP_ROOT / "_journal").glob("*.tmp"))
    stale += [p for p in (BACKUP_ROOT / "_staging").glob("*") if p.is_dir() and p.name not in active]
    for save_dir in BACKUP_ROOT.glob("*__HonourMode"):  # 空壳快照(没有 .lsv): 空的或只剩清单的删, 带其它文件的挪到 _replaced 留证
        for p in save_dir.iterdir():
            if p.is_dir() and not p.name.endswith(".tmp") and not p.name.startswith("_") and not (p / "HonourMode.lsv").exists():  # noqa: E501
                if p.stat().st_mtime < cutoff:
                    others = [f for f in p.iterdir() if f.name != "_manifest.json"]
                    if others:
                        aside = BACKUP_ROOT / "_replaced" / f"{p.name}-shell"
                        aside.parent.mkdir(parents=True, exist_ok=True)
                        p.rename(aside)
                        log(f"清理: 空壳快照 {save_dir.name}/{p.name} 含未知文件, 已挪到 {aside}")
                        n += 1
                    else:
                        stale.append(p)
    for p in stale:
        try:
            if p.stat().st_mtime < cutoff:
                if p.is_dir():
                    shutil.rmtree(p, ignore_errors=True)
                else:
                    p.unlink(missing_ok=True)
                n += 1
        except FileNotFoundError:
            pass
    if n:
        log(f"清理: 删除 {n} 个残留的半截产物")
    return n


def prune_replaced(keep: int = 20, protect: str | None = None) -> int:
    """_replaced 只保留最近 keep 次替换下来的现场存档(备份区才是安全网, 这里只是后悔药); 返回删除数量.
    protect 是这次刚替换下来的那份, 时钟回拨时也不会被当旧货删"""
    d = BACKUP_ROOT / "_replaced"
    if not d.is_dir() or not require_user():
        return 0
    entries = sorted(p for p in d.iterdir() if p.is_dir())
    victims = [p for p in entries[:-keep] if p.name != protect] if len(entries) > keep else []
    for v in victims:
        shutil.rmtree(v, ignore_errors=True)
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
    if not require_user():
        return 1
    try:
        for note in recover_journal():  # 必须先于 cleanup_stale_tmp: _staging 里可能还有旧现场存档的唯一副本
            log(note)
    except Exception as e:  # 复原出错不能让守护进入 systemd 重启循环; 下次巡检再试
        log(f"错误: 启动复原异常: {e}")
    try:
        cleanup_stale_tmp()
    except Exception as e:  # 清理出问题不能挡住守护启动
        log(f"错误: 启动清理异常: {e}")
    log(f"守护模式启动: 监控 {SAVES_DIR} (每 {args.interval}s 检查, 保留 {KEEP} 份)")
    last_sig: dict[str, tuple[int, float]] = {}
    existed: set[str] = set()
    errors: dict[str, int] = {}
    last_housekeeping = time.monotonic()
    profile_stamp, warned = None, set()  # 档案 mtime 变化才重读; 每局只通知一次, 存档消失后重新武装
    while True:
        try:
            locked = restore_lock_save()  # 正在恢复的那一局: 不报警、不快照
            saves = honour_saves()
            names = {s.name for s in saves}
            for name in existed - names:
                if name == locked or name == restore_lock_save():  # 决策点再看一眼锁, 循环顶部那次可能已过期
                    continue
                snaps = snapshots_for(name)
                latest = snaps[-1].name if snaps else "无"
                log(f"⚠⚠⚠ 存档 {name} 已消失(团灭删档或手动删除)! "
                    f"最近备份: {latest} — 打开「荣誉救星」恢复")
                if not notify(f"{save_label(name)} 的荣誉存档已消失",
                              f"最近备份: {latest}。团灭或手动删除都会这样; "
                              f"退出游戏后打开「荣誉救星」即可恢复。"):
                    log("提示: 未安装 notify-send, 无法发系统通知")
            # 被锁的那一局若在锁期间消失, 先留在 existed 里: 解锁后还没回来就补报警
            existed = (names | {locked}) if locked in existed else names
            stamp = PROFILE8.stat().st_mtime_ns if PROFILE8.exists() else None
            if stamp != profile_stamp:  # 档案变了: 看本局是否被列进 DisabledSingleSaveSessions
                profile_stamp = stamp
                disabled = set(profile_disabled_sessions())
                for s in saves:
                    listed = s.name.split("__")[0] in disabled
                    if not listed and s.name in warned and not save_honour_off(s / "HonourMode.lsv").get("off"):
                        warned.discard(s.name)  # 档案不再列它、存档内也没标记: 重新武装, 再被列进来时再提醒
                    if listed and s.name not in warned:
                        warned.add(s.name)
                        _warn_honour_off(s.name, "档案 profile8.lsf 把这一局列进了 DisabledSingleSaveSessions")
            warned &= names  # 存档消失后重新武装, 再出现(或被恢复)时再提醒一次
            for s in saves:
                try:
                    sig = folder_signature(s)
                    first = s.name not in last_sig  # 首见(含守护停机期间的变化)也快照一次, 去重会消化没变的
                    if s.name != locked and s.name != restore_lock_save() and (first or sig != last_sig[s.name]):
                        errors.pop(s.name, None)
                        dest = snapshot(s, "启动补拍" if first else "自动")
                        if dest is None:
                            notify(f"{save_label(s.name)} 的自动备份未成功",
                                   f"存档 {s.name} 本次快照被放弃(持续写入超时或校验不过); 下次检测到变化时再试。",
                                   urgency="normal")
                        elif s.name not in warned and save_honour_off(dest / "HonourMode.lsv").get("off"):
                            warned.add(s.name)
                            _warn_honour_off(s.name, "存档内 DisabledSingleSave 为真(已被转为自定义模式)")
                    last_sig[s.name] = sig
                except Exception as e:  # 一局的意外不能拖垮其它局; 只在第一次通知, 不每轮弹窗
                    if _log_once(errors, s.name, f"错误: 自动快照异常: {e}") == 1:
                        notify(f"{save_label(s.name)} 的自动备份出错", f"{e}", urgency="normal")
        except Exception as e:
            log(f"错误: 守护循环异常: {e}")
        time.sleep(args.interval)
        if time.monotonic() - last_housekeeping > 3600:  # 每小时: 清残留 + 复原未竟恢复(GUI 被杀时由守护补做)
            last_housekeeping = time.monotonic()
            try:
                for note in recover_journal():
                    log(note)
                cleanup_stale_tmp()
            except Exception as e:
                log(f"错误: 例行维护异常: {e}")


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


class RestoreError(Exception):
    """恢复流程里可预期的问题; 捕获后自动回滚"""


class _Crash(RuntimeError):
    """测试用: 模拟断电/被杀, 穿过所有 except 只留日志在现场"""


def restore_lock_path() -> Path:
    return BACKUP_ROOT / "_restore.lock"


def _pid_alive(pid) -> bool:
    """进程还在吗: kill(pid, 0) 报 ESRCH 是不在, 报 EPERM 是在但属于别的用户"""
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def write_lock(save_name: str, stamp: str | None = None) -> None:
    write_json(restore_lock_path(), {"save": save_name, "pid": os.getpid(), "journal": stamp,
                                     "since": datetime.now().isoformat(timespec="seconds")})


def remove_lock() -> None:
    """摘锁: 只摘自己上的, 或持锁进程已经不在的"""
    p = restore_lock_path()
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return
    if d.get("pid") == os.getpid() or not _pid_alive(d.get("pid")):
        try:
            p.unlink()
        except FileNotFoundError:
            pass


def _lock_info() -> dict | None:
    """活锁的信息: 持锁进程还在、锁没超过 24 小时(PID 复用兜底)、且其日志没到终态; 否则 None"""
    try:
        d = json.loads(restore_lock_path().read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(d, dict) or not _pid_alive(d.get("pid")):
        return None
    try:
        since = datetime.fromisoformat(d.get("since") or "")
        if (datetime.now() - since).total_seconds() > 86400:
            return None  # PID 复用兜底: 一天以上还活着的恢复不可信
    except Exception:
        pass  # 没有/解析不了 since 就只看进程在不在
    stamp = d.get("journal")
    if stamp:
        try:
            phase = json.loads((journal_dir() / f"{stamp}.json").read_text(encoding="utf-8")).get("phase")
            if phase in ("done", "rolled_back", "aborted"):
                return None
        except Exception:
            pass
    return d


def restore_lock_save() -> str | None:
    """当前恢复锁对应的存档名; 没有锁、或持锁进程已经不在了, 返回 None"""
    d = _lock_info()
    return d.get("save") if d else None


def journal_dir() -> Path:
    return BACKUP_ROOT / "_journal"


def staging_dir() -> Path:
    return BACKUP_ROOT / "_staging"


def write_journal(stamp: str, data: dict) -> None:
    write_json(journal_dir() / f"{stamp}.json", data)


def _drop_staging(staging: Path) -> None:
    """清掉这次恢复的暂存目录; _staging 空了也一并摘掉"""
    shutil.rmtree(staging.parent, ignore_errors=True)
    try:
        if staging_dir().exists() and not any(staging_dir().iterdir()):
            staging_dir().rmdir()
    except OSError:
        pass  # 非空或没权限都无妨: 下次清理再试, 不能因此炸掉调用方


def load_manifest_state(snap: Path):
    """返回 (状态, files): ("ok", dict) / ("missing", None) / ("corrupt", None). 损坏不等于缺失, 调用方要区分"""
    p = snap / "_manifest.json"
    if not p.exists():
        return "missing", None
    try:
        files = json.loads(p.read_text(encoding="utf-8"))["files"]
        if not isinstance(files, dict):
            raise ValueError("files 不是对象")
        return "ok", files
    except Exception:
        return "corrupt", None


def load_manifest(snap: Path) -> dict | None:
    """读快照落地时写的 _manifest.json(只要 files 字典); 缺失或损坏返回 None"""
    return load_manifest_state(snap)[1]


def verify_snapshot(snap: Path) -> str | None:
    """一份快照的完整体检(只读): LSPK 结构校验 + 与落地清单逐文件比对; 返回 None 表示完好"""
    lsv = snap / "HonourMode.lsv"
    if not lsv.exists():
        return "缺少 HonourMode.lsv"
    problem = lsv_error(lsv)
    if problem is not None:
        return problem + (" (结构校验器不可用)" if _LSV_CHECK_UNAVAILABLE else "")
    state, recorded = load_manifest_state(snap)
    if state == "corrupt":
        return "清单损坏, 无法与落地时比对"
    if recorded is not None:
        problem = verify_tree(snap, recorded)
        if problem is not None:
            problem = f"与落地清单不符({problem})"
    return problem


def _clear_dest(dest: Path, manifest: dict, replaced: Path) -> None:
    """清掉现场路径上"我们的副本": 内容与清单一致才删; 不一致的(游戏/Steam 在窗口里写了新东西)绝不能删,
    挪到 _replaced/<戳>-prerollback 留证"""
    if not dest.exists():
        return
    if verify_tree(dest, manifest) is None:
        shutil.rmtree(dest)
        return
    aside = replaced.with_name(replaced.name + "-prerollback")
    aside.parent.mkdir(parents=True, exist_ok=True)
    dest.rename(aside)
    log(f"现场目录内容不是工具写入的副本, 已整个挪到 {aside} 留证, 没有删除任何东西")


def rollback_restore(j: dict) -> str:
    """恢复中途失败后的复原: 让现场回到恢复前的样子. 返回 rolled_back / incomplete
    全靠内容识别哪个目录是旧现场存档(清单比对), 不靠位置猜"""
    dest, staging, replaced = Path(j["dest"]), Path(j["staging"]), Path(j["replaced"])
    live_before = j.get("live_before")
    try:
        if dest.exists() and live_before is not None and verify_tree(dest, live_before) is None:
            return "rolled_back"  # 现场原封未动
        if live_before is None:  # 恢复前就没有现场存档: 去掉副本, 回到团灭状态(备份还在)
            _clear_dest(dest, j["manifest"], replaced)
            return "rolled_back"
        olds = [p for p in (replaced, staging) if p.exists() and verify_tree(p, live_before) is None]
        if not olds:  # 旧档找不到就绝不动现场路径上的任何东西
            return "incomplete"
        _clear_dest(dest, j["manifest"], replaced)  # 走到这里 dest 只可能是没通过校验的新副本, 但仍按内容核对
        olds[0].rename(dest)
        fsync_path(dest.parent, True)
        if replaced.parent.exists() and not any(replaced.parent.iterdir()):
            replaced.parent.rmdir()  # 这次恢复没留下被替换的存档, 不留空目录
        return "rolled_back" if verify_tree(dest, live_before) is None else "incomplete"
    except Exception as e:
        log(f"⚠️ 自动复原遇到问题: {e}")
        return "incomplete"


def recover_journal() -> list[str]:
    """完成或回滚上次没做完的恢复(断电/被杀). 幂等, 守护与 GUI 启动时调用. 返回处理说明.
    判断全靠内容: dest 是新副本/旧现场, staging 是新副本/旧现场, replaced 是旧现场, 逐一比对清单;
    日志阶段还停在 copying 的, 现场存档一个字节都没动过, 只需清理暂存;
    持锁进程还活着且不是自己的, 这份日志是别人正在进行的恢复, 不碰"""
    notes = []
    if not require_user():
        return ["以 root 运行, 未复原上次未竟的恢复(请以普通用户运行守护或 GUI)"]
    d = journal_dir()
    if not d.is_dir():
        return notes
    for p in sorted(d.glob("*.json")):
        try:
            j = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        dest, staging, replaced = Path(j["dest"]), Path(j["staging"]), Path(j["replaced"])
        if j.get("phase") in ("done", "rolled_back", "aborted"):
            staging.parent.exists() and shutil.rmtree(staging.parent, ignore_errors=True)  # 崩在写 done 之后的暂存残留
            continue
        info = _lock_info()
        if info and info.get("save") == j["save"] and info.get("pid") != os.getpid():
            continue  # 别人的恢复还在进行
        manifest, live_before, had_live = j["manifest"], j.get("live_before"), j.get("had_live")
        outcome = "incomplete"
        try:
            if j.get("phase") == "copying":
                outcome = "aborted"
            else:
                dest_is_new = dest.exists() and verify_tree(dest, manifest) is None
                dest_is_old = bool(had_live and live_before is not None and dest.exists()
                                   and verify_tree(dest, live_before) is None)
                staging_is_new = staging.exists() and verify_tree(staging, manifest) is None
                staging_is_old = bool(had_live and live_before is not None and staging.exists()
                                      and verify_tree(staging, live_before) is None)
                replaced_is_old = bool(had_live and replaced.exists() and
                                       (live_before is None or verify_tree(replaced, live_before) is None))
                if dest_is_new:  # 新副本已就位; 交换后旧现场还躺在 staging 的话归档到 _replaced
                    if had_live and not replaced.exists() and staging_is_old:
                        replaced.parent.mkdir(parents=True, exist_ok=True)
                        staging.rename(replaced)
                        fsync_path(replaced.parent, True)
                    outcome = "done"
                elif dest_is_old:  # 还没动现场就中断
                    outcome = "aborted"
                elif staging_is_new:  # 新副本在暂存, 现场已空或是坏副本: 放进去(旧档已在 _replaced)
                    _clear_dest(dest, manifest, replaced)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    staging.rename(dest)
                    fsync_path(dest.parent, True)
                    outcome = "done"
                elif had_live and (replaced_is_old or staging_is_old):  # 新副本没了/坏了, 旧档在手: 回滚
                    _clear_dest(dest, manifest, replaced)
                    (replaced if replaced_is_old else staging).rename(dest)
                    fsync_path(dest.parent, True)
                    outcome = "rolled_back"
                elif not had_live:
                    outcome = "aborted"
        except Exception as e:
            notes.append(f"恢复日志 {p.stem} 处理出错: {e}")
        j["phase"] = outcome
        j["recovered"] = datetime.now().isoformat(timespec="seconds")
        try:
            write_journal(p.stem, j)
        except Exception as e:
            notes.append(f"恢复日志 {p.stem} 写回失败: {e}")
        _drop_staging(staging)
        label = save_label(j["save"])
        notes.append({
            "done": f"{label}: 上次未完成的恢复已自动完成",
            "rolled_back": f"{label}: 上次未完成的恢复已自动回滚到恢复前的存档",
            "aborted": f"{label}: 上次恢复在动现场存档之前中断, 已清理暂存",
        }.get(outcome, f"{label}: 上次恢复中断且无法自动复原, 请检查 {dest}"))
        if outcome == "incomplete":
            notify(f"{label} 的恢复需要人工处理", f"自动复原失败, 现场存档目录: {dest}; 旧存档可能在 {replaced}")
    remove_lock()  # 只会摘自己上的或持锁进程已不在的
    return notes


def cmd_restore(args):
    if not require_user():
        return 1
    saves = honour_saves()
    chosen_name = getattr(args, "save", None)
    if chosen_name:
        # GUI 把所选备份所属的存档名显式传进来; 指定了就写回它, 现场有没有这个存档都一样
        if ("/" in chosen_name or chosen_name.startswith(("_", "."))
                or not chosen_name.endswith("__HonourMode")):
            log(f"✋ 存档名不合法: {chosen_name} (应是 Story/ 下以 __HonourMode 结尾的单段目录名)")
            return 1
        target_name = chosen_name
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
    want = getattr(args, "snap", None)
    if want is not None:  # 按目录名选(GUI 用): 只接受这里枚举出来的名字, 不是路径
        matches = [p for p in snaps if p.name == want]
        if len(matches) != 1:
            log(f"✋ 没有名为 {want} 的备份")
            return 1
        chosen = matches[0]
    else:
        idx = args.id if args.id is not None else args.num
        if idx is None:
            idx = len(snaps)
        if not (1 <= idx <= len(snaps)):
            log(f"--id 超出范围 1..{len(snaps)}")
            return 1
        chosen = snaps[idx - 1]
    dest = SAVES_DIR / target_name
    if args.dry_run:
        log(f"[dry-run] 将把 {chosen} 复制回 {dest}"
            + ("(现场存档会先移入 _replaced)" if dest.exists() else "(现场没有这一局的存档, 将重建)"))
        return 0
    # 预检: 备份本身必须完好, 否则一个字节都不碰现场
    problem = verify_snapshot(chosen)
    if problem is not None:
        log(f"✋ 备份 {chosen.name} 校验不过({problem}), 没有改动任何文件")
        return 1
    manifest = load_manifest(chosen) or folder_manifest(chosen)
    if game_running():
        log("✋ BG3 正在运行! 请先完全退出游戏再恢复")
        return 1
    other = restore_lock_save()
    if other:
        log(f"✋ 另一个恢复正在进行(存档 {other}), 请稍后再试")
        return 1
    for note in recover_journal():
        log(note)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    staging = staging_dir() / stamp / target_name
    replaced = BACKUP_ROOT / "_replaced" / stamp / target_name
    journal = dict(save=target_name, src=str(chosen), dest=str(dest), staging=str(staging),
                   replaced=str(replaced), had_live=dest.exists(), manifest=manifest,
                   live_before=None, phase="copying",
                   started=datetime.now().isoformat(timespec="seconds"))
    try:
        write_lock(target_name, stamp)  # 锁与日志都在 try 里: 写失败也会在 finally 摘锁
        write_journal(stamp, journal)
        staging.parent.mkdir(parents=True)
        shutil.copytree(chosen, staging, ignore=lambda d, names: ["_manifest.json"] if Path(d) == chosen else [])
        fsync_tree(staging)
        problem = verify_tree(staging, manifest)
        if problem is not None:
            raise RestoreError(f"暂存副本与清单不符({problem})")
        if game_running():
            raise RestoreError("BG3 刚刚启动了, 放弃恢复")
        journal["live_before"] = folder_manifest(dest) if dest.exists() else None
        journal["phase"] = "placing"
        write_journal(stamp, journal)
        if dest.exists():
            replaced.parent.mkdir(parents=True, exist_ok=True)
            if exchange_dirs(dest, staging):
                # 零窗口: 这一瞬间起 dest 已是新副本, 旧现场目录到了 staging 路径上
                _fault("after_exchange")
                staging.rename(replaced)
                fsync_path(replaced.parent, True)
            else:
                dest.rename(replaced)
                _fault("after_move")
                staging.rename(dest)
            log(f"现有存档已移入回收站: {replaced.parent}")
        else:
            staging.rename(dest)
        _fault("after_place")
        fsync_path(dest.parent, True)
        problem = verify_tree(dest, manifest)
        if problem is not None:
            raise RestoreError(f"恢复后的存档与清单不符({problem})")
        journal["phase"] = "done"
        try:
            write_journal(stamp, journal)
        except Exception as e:  # 恢复已经完成并复核过, 日志写不回去不该把它回滚掉
            log(f"提示: 恢复已完成, 但日志写回失败({e}); 下次启动的复原会按内容判定为 done")
    except _Crash:
        raise
    except Exception as e:
        log(f"✋ 恢复失败: {e}")
        outcome = "aborted" if journal["phase"] == "copying" else rollback_restore(journal)
        journal["phase"] = outcome
        write_journal(stamp, journal)
        _drop_staging(staging)
        remove_lock()
        tail = {"rolled_back": "已回滚到恢复前的存档。", "aborted": "现场存档未改动。"}.get(outcome, "自动复原未成功, 请打开「荣誉救星」检查。")
        notify(f"{save_label(target_name)} 的恢复失败", f"{e}。{tail}")
        return 1
    finally:
        remove_lock()
    _drop_staging(staging)
    log(f"✅ 已恢复 {chosen.name} → {dest}")
    log(f"✅ 全文件 md5 与清单一致: {manifest.get('HonourMode.lsv', [0, ''])[1][:12]}…")
    log("启动游戏后若存档列表没刷新, 重启一次游戏")
    prune_replaced(protect=stamp)
    return 0


def cmd_verify(args):
    """只读体检: 对所有存档的所有快照做结构校验 + 清单比对; 任一份有问题返回 1.
    --write-manifests 是唯一写操作: 只给"没有清单且结构完好"的旧快照补清单; 清单损坏的报 ✗ 不碰"""
    only = getattr(args, "save", None)
    write = getattr(args, "write_manifests", False)
    if write and not require_user():
        return 1
    names = [n for n in backup_save_names() if not only or n == only]
    if not names:
        print("备份区没有存档")
        return 1
    bad = 0
    for name in names:
        snaps = snapshots_for(name)
        live = "有现场存档" if any(s.name == name for s in honour_saves()) else "无现场存档"
        print(f"\n{save_label(name)} ({name}) — {len(snaps)} 份, {live}")
        for p in snaps:
            problem = verify_snapshot(p)
            state, _ = load_manifest_state(p)
            note = "" if state == "ok" else "  (无清单, 只做了结构校验)"
            if _LSV_CHECK_UNAVAILABLE:
                note += "  (解包器不可用, 未做结构校验)"
            if problem is None and state == "missing" and write:
                write_json(p / "_manifest.json",
                           {"created": datetime.now().isoformat(timespec="seconds"), "files": folder_manifest(p),
                            "backfilled": True, "note": "补写的清单以当前内容为准, 未经落地时校验"})
                note = "  (已按当前内容补写清单)"
            print(f"  {p.name}  {'OK' if problem is None else '✗ ' + problem}{note}")
            bad += problem is not None
    print(f"\n结论: {'全部完好' if bad == 0 else f'{bad} 份有问题'}")
    return 0 if bad == 0 else 1


def cmd_prune(args):
    """立即执行轮转清理(只读计数为 0 时也返回 0, 不把删除份数当退出码)"""
    if not require_user():
        return 1
    n = sum(prune(d.name) for d in BACKUP_ROOT.glob("*__HonourMode"))
    if not n:
        print("无需清理")
    return 0


def cmd_honour(args):
    """只读: 每一局的荣誉模式状态(存档内标记 + 档案禁用列表)"""
    disabled = set(profile_disabled_sessions())
    saves = honour_saves()
    if not saves:
        print("未找到荣誉模式存档")
    for s in saves:
        state = save_honour_off(s / "HonourMode.lsv")
        in_profile = s.name.split("__")[0] in disabled
        flag = state.get("off", False)
        print(f"{save_label(s.name)} ({s.name}): " + ("已关闭" if flag or in_profile else "荣誉模式")
              + (f"  存档内 DisabledSingleSave={state.get('single_save_disabled')}" if state else "  (存档内标记未读到)")
              + ("  档案已列入禁用" if in_profile else ""))
    if disabled:
        print(f"档案禁用列表: {', '.join(sorted(disabled))}")
    return 0


def cmd_delete(args):
    if args.id is None:
        log("delete 需要 --id")
        return 1
    if not require_user():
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
    r.add_argument('--snap', metavar='目录名', default=None, help='按备份目录名(见 list)选快照, 不按序号')
    r.add_argument('--dry-run', action='store_true', help='只演示不实际执行')
    sub.add_parser("prune", help="清理超额旧备份")
    d = sub.add_parser("delete", help="删除指定备份")
    d.add_argument("--id", type=int, default=None)
    sub.add_parser("status", help="当前状态")
    sub.add_parser("honour", help="每一局的荣誉模式状态(只读)")
    v = sub.add_parser("verify", help="校验所有备份的完整性(只读)")
    v.add_argument('--save', metavar='存档名', default=None, help='只校验这一个存档')
    v.add_argument('--write-manifests', action='store_true',
                   help='给没有清单且结构完好的旧快照补写 _manifest.json(这是本命令唯一的写操作)')
    args = ap.parse_args()
    cmds = {"backup": cmd_backup, "watch": cmd_watch, "list": cmd_list,
            "restore": cmd_restore, "prune": cmd_prune,
            "delete": cmd_delete, "status": cmd_status, "verify": cmd_verify, "honour": cmd_honour}
    sys.exit(cmds[args.cmd](args))


if __name__ == "__main__":
    main()
