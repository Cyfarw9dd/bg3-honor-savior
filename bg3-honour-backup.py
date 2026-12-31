#!/usr/bin/env python3
"""BG3 Honour Mode save backup tool

Usage:
  bg3-honour-backup.py status                # show save and backup status
  bg3-honour-backup.py honour                # Honour Mode state of every run (in-save flags + profile disable list, read-only)
  bg3-honour-backup.py backup                # run one manual backup immediately
  bg3-honour-backup.py watch [-i seconds]    # daemon mode: watch the save, snapshot automatically once stable
  bg3-honour-backup.py list                  # list all backups
  bg3-honour-backup.py restore [N] [--id N] [--save 存档名] [--dry-run]   # restore a backup (the game must have exited)
  bg3-honour-backup.py prune                 # run the rotation cleanup immediately
  bg3-honour-backup.py delete --id N         # delete a specific backup

Design notes:
  - Only Story/*__HonourMode folders (Honour Mode saves) are processed
  - The live save is never written in place; the only removal is a rename within the same filesystem into the _replaced/ recycle bin
  - Before a snapshot, wait for the files to become "stable" (size + mtime unchanged for 1.5 s); after copying, re-check the signature and run the LSPK structural check, discarding the copy on failure
  - Every snapshot carries _manifest.json (per-file md5); fsync before landing, then an atomic rename
  - Restore: verify the backup first → copy to _staging and verify file by file → atomic exchange (renameat2) → re-verify; roll back automatically on failure;
    _journal/ is written throughout, and after power loss or a kill the daemon or GUI completes or rolls it back at startup
  - Before a snapshot, compare the md5 of HonourMode.lsv; if it matches the latest backup of that save, no new snapshot is created (only the screenshot is refreshed)
  - In watch mode a system notification (notify-send) is sent when the save disappears (a party wipe deletes it) or an automatic snapshot fails
  - Honour Mode being turned off (DisabledSingleSave true inside the save, or profile8.lsf listing it in DisabledSingleSaveSessions) is notified only once
  - Saves directory: BG3_SAVES_DIR env var > the Steam library whose libraryfolders.vdf lists 1086940 > the default library ~/.local/share/Steam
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


def _load_tr():
    """Load bg3_i18n.tr by file path (running via the ~/bin symlinks puts another directory first on sys.path, so a plain import is unreliable).
    Registered under sys.modules so the GUI, the tests and this core share one instance (set_language then reaches every caller);
    returns None when the module is missing or lacks tr, and the caller degrades to the passthrough"""
    try:
        mod = sys.modules.get("bg3_i18n")
        if mod is None:
            import importlib.util as importutil
            spec = importutil.spec_from_file_location("bg3_i18n", Path(__file__).resolve().with_name("bg3_i18n.py"))
            mod = importutil.module_from_spec(spec)
            sys.modules["bg3_i18n"] = mod
            spec.loader.exec_module(mod)
        fn = getattr(mod, "tr", None)
        return fn if callable(fn) else None
    except Exception:
        return None


def _tr_passthrough(text, *args, **kwargs):
    """Same contract as tr when the i18n module is unavailable: everything stays Chinese, args are still formatted"""
    try:
        return text.format(*args, **kwargs) if (args or kwargs) else text
    except (IndexError, KeyError):
        return text


tr = _load_tr() or _tr_passthrough  # Notification titles/bodies go through tr; logs and CLI output stay Chinese by design


def _saves_dir(env: str | None = None, vdf: Path | None = None, home: Path | None = None) -> Path:
    """The saves directory Story/: BG3_SAVES_DIR env var > the Steam library with 1086940 installed > the default library.

    The Proton prefix compatdata/1086940 follows the library the game is installed in, so libraryfolders.vdf is read first rather than assuming the default library.
    The parameters exist only for tests to substitute; normally they are not passed"""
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
    # One section per library: "path" "…" { … "apps" { "appid" "size" … } … }; take the first library that has 1086940 installed
    for m in re.finditer(r'"path"\s+"([^"]+)"(.*?)(?="path"\s+"|\Z)', text, re.S):
        if re.search(r'"1086940"\s+"', m.group(2)):
            return Path(m.group(1).replace("\\\\", "\\")) / rel
    return home / ".local/share/Steam" / rel


SAVES_DIR = _saves_dir()
BACKUP_ROOT = Path.home() / "backups/bg3-honour"
PROFILE8 = SAVES_DIR.parent.parent / "profile8.lsf"  # Player profile: sessions whose Honour Mode was turned off are recorded in its DisabledSingleSaveSessions
ZERO_GUID = "00000000-0000-0000-0000-000000000000"
KEEP = 50
STABLE_SECONDS = 1.5
GAME_PATTERNS = ("bg3.exe", "bg3_dx11.exe", "bg3_vulkan.exe", "LariLauncher.exe", "Baldurs Gate 3/Bin/")  # The last entry is a fallback matching the install path, so a renamed exe is still recognised


def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def _log_once(counter: dict, key: str, msg: str) -> int:
    """Log the first occurrence of a problem, then once every 50 occurrences, so the log is not spammed; return the occurrence count (the caller decides whether to notify based on it)"""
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
    """(total size, newest mtime) — used to tell whether the save is still changing"""
    size, mtime = 0, 0.0
    for f in save_dir.rglob("*"):
        if f.is_file():
            size += f.stat().st_size
            mtime = max(mtime, f.stat().st_mtime)
    return size, mtime


def wait_stable(save_dir: Path, timeout: float = 30.0) -> bool:
    """Wait for writes to the save to stop; return whether it has stabilised"""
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
    """System notification (notify-send → freedesktop Notifications, Plasma's native popup).
    critical stays on screen until the user handles it and is reserved only for "存档消失/恢复失败/需人工处理"; transient failures use normal.
    Returns False when notify-send is not installed, there is no graphical session, or the call fails"""
    exe = shutil.which("notify-send")
    if not exe:
        return False
    try:
        r = subprocess.run([exe, "-u", urgency, "-a", tr("BG3 荣誉救星"), "-i", "dialog-warning",
                            title, body], capture_output=True, timeout=5)
        return r.returncode == 0
    except Exception:
        return False


def require_user() -> bool:
    """Called before write operations: running as root would leave root-owned files in the game saves directory and the backup area, which neither the game nor the daemon could write"""
    if os.geteuid() == 0:
        log("拒绝: 不要以 root 运行, 会在游戏存档目录和备份区留下 root 文件")
        return False
    return True


def file_md5(path: Path) -> str | None:
    """md5 of a file; None when the file does not exist"""
    import hashlib
    return hashlib.md5(path.read_bytes()).hexdigest() if path.exists() else None


def fsync_path(path: Path, is_dir=False) -> None:
    """Flush a file's (or directory's) already-written data to disk; skipping this before a rename can yield zero-length files after power loss"""
    fd = os.open(path, os.O_RDONLY | (os.O_DIRECTORY if is_dir else 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def fsync_tree(root: Path) -> None:
    for f in root.rglob("*"):
        if f.is_file():
            fsync_path(f)
    for f in sorted(root.rglob("*"), reverse=True):  # Subdirectories too: a directory entry is not persisted by fsyncing its files
        if f.is_dir():
            fsync_path(f, True)
    fsync_path(root, True)


def write_json(path: Path, obj) -> None:
    """Atomically write JSON: write .tmp and fsync first, then rename over it; an interruption only leaves a .tmp, never half a JSON file"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    fsync_path(tmp)
    tmp.replace(path)
    fsync_path(path.parent, True)


def folder_manifest(root: Path) -> dict:
    """{relative path: [size, md5]}; only the snapshot root's _manifest.json and leftover *.tmp are skipped (files starting with _ inside save content still count)"""
    out = {}
    for f in sorted(root.rglob("*")):
        if f.is_file() and not (f.parent == root and (f.name == "_manifest.json" or f.name.endswith(".tmp"))):
            out[str(f.relative_to(root))] = [f.stat().st_size, file_md5(f)]
    return out


def verify_tree(root: Path, manifest: dict) -> str | None:
    """Compare directory contents against the manifest item by item (file set + size + md5); None when they match, otherwise a description of the differences"""
    actual = folder_manifest(root)
    if actual == manifest:
        return None
    missing = sorted(set(manifest) - set(actual))
    extra = sorted(set(actual) - set(manifest))
    changed = sorted(k for k in set(actual) & set(manifest) if actual[k] != manifest[k])
    return f"缺 {missing} 多 {extra} 内容变了 {changed}"


_VERIFY_LSV = None
_LSV_CHECK_UNAVAILABLE = False  # True when the unpacker could not be loaded: verify then flags "未做结构校验"
_INSPECTOR = None


def inspector():
    """Lazily load the unpacker module (parsing logic belongs to bg3-save-inspect.py); return None when it cannot be loaded and let the caller degrade"""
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


_VERIFY_LSV = None  # Structural check function: tests may inject one (set a callable); by default verify_lsv is taken from the unpacker


def lsv_error(path: Path) -> str | None:
    """.lsv structural check (parsing logic belongs to bg3-save-inspect.py); None means it passed.
    Skipped (returns None) when the unpacker cannot be loaded, so a healthy snapshot is not rejected for that"""
    global _VERIFY_LSV
    if _VERIFY_LSV is None:
        mod = inspector()
        if mod is None:
            return None
        _VERIFY_LSV = mod.verify_lsv
    try:
        return _VERIFY_LSV(path)
    except Exception as e:  # A bug in the checker itself must not blow up the snapshot
        return f"校验异常: {e!r}"


def profile_disabled_sessions() -> list[str]:
    """DisabledSingleSaveSessions from the profile8.lsf profile: session GUIDs (lowercase) whose Honour Mode was turned off; [] when it cannot be read"""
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
    """Honour Mode state inside the save (read-only, from meta.lsf in the .lsv): {leader, session, single_save_disabled, dishonor, off}
    off = DisabledSingleSave is true, or DishonorDifficultySelection is not the zero GUID; {} when it cannot be read"""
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
    notify(tr("{0} 的荣誉模式已被关闭", save_label(save_name)),
           tr("{0}。多半是团灭后选了「以自定义模式继续」。退出游戏后打开「荣誉救星」恢复团灭前的快照; "
              "存档侧标记会随之还原, 档案侧的标记需另行处理(复活功能未实现)。", tr(why)))


def exchange_dirs(a: Path, b: Path) -> bool:
    """renameat2(RENAME_EXCHANGE): atomically exchange two directories; at every instant both paths hold a complete directory.
    Returns False when the kernel or filesystem does not support it, and the caller falls back to two renames"""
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


_FAULT = {"at": None}  # For tests: set to a checkpoint name; reaching it raises, simulating power loss or a kill


def _fault(point: str) -> None:
    if _FAULT["at"] == point:
        _FAULT["at"] = None
        raise _Crash(f"注入故障: {point}")


def _valid_or_none(snap: Path, logger=log) -> Path | None:
    """A same-named snapshot that already exists: return it when intact, otherwise log one line and return None (a broken snapshot is not treated as the result)"""
    problem = verify_snapshot(snap)
    if problem is not None:
        logger(f"警告: 已存在的快照 {snap.name} 校验不过({problem}), 不当作本次结果")
        return None
    logger(f"跳过: {snap.name} 已由另一进程备份")
    return snap


def _refresh_manifest(snap: Path, thumb_updated=False) -> None:
    """Rewrite a snapshot's _manifest.json (called after dedup replaces the screenshot); keeps the original created and records thumb_updated"""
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
    """Snapshot a save folder into the backup area and return the snapshot directory; any step that fails returns None and leaves no debris.
    Wait for stable → dedup → copy to .tmp → structural check + no further writes during the copy → write the manifest → fsync → atomic rename"""
    if not require_user():
        return None
    t = datetime.now()
    dest = BACKUP_ROOT / save_dir.name / t.strftime("%Y%m%d-%H%M%S")
    for _ in range(60):  # A snapshot already exists in that second (GUI and daemon racing): postpone by one second instead of returning the old snapshot as the result
        if not dest.exists():
            break
        t += timedelta(seconds=1)
        dest = BACKUP_ROOT / save_dir.name / t.strftime("%Y%m%d-%H%M%S")
    else:
        log(f"跳过: {save_dir.name} 一分钟内已有 60 份快照, 不再追加")
        return None
    tmp = dest.with_name(f"{dest.name}.{time.time_ns()}.tmp")  # Unique per call, so concurrent processes do not delete each other's
    if not wait_stable(save_dir):
        log(f"警告: {save_dir.name} 持续写入超时, 放弃本次快照")
        return None
    sig = folder_signature(save_dir)  # Signature once stable; if it changes again during the copy the game is writing, and this copy is unusable
    # Content dedup: when the live save matches the latest backup, no new snapshot is created; only the screenshot is replaced with the newest one
    snaps = snapshots_for(save_dir.name)
    live_lsv, live_webp = save_dir / "HonourMode.lsv", save_dir / "HonourMode.WebP"
    if snaps and live_lsv.exists():
        latest = snaps[-1]
        if file_md5(live_lsv) == file_md5(latest / "HonourMode.lsv"):
            thumb = latest / "HonourMode.WebP"
            if live_webp.exists() and (not thumb.exists() or
                                       thumb.read_bytes() != live_webp.read_bytes()):
                tmp_thumb = thumb.with_name("_thumb.tmp")  # The _ prefix: an interrupted leftover is not counted by the manifest and gets cleaned up
                shutil.copy2(live_webp, tmp_thumb)
                fsync_path(tmp_thumb)
                tmp_thumb.replace(thumb)
                _refresh_manifest(latest, thumb_updated=True)  # The manifest must follow the changed screenshot, or verify and the restore pre-check misjudge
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
        if not (tmp / "HonourMode.lsv").exists():  # A concurrent process may have deleted our .tmp (an old-version leftover path); an empty shell must never land
            raise FileNotFoundError("暂存目录里没有 HonourMode.lsv")
        if dest.exists():  # Another process (GUI/daemon) landed first in the same second: if theirs is valid it counts and ours is discarded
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
    """Save names in the backup area (sorted by name); entries starting with _ are auxiliary directories (_replaced etc.), not snapshots, and are excluded"""
    if not BACKUP_ROOT.is_dir():
        return []
    return sorted(d.name for d in BACKUP_ROOT.iterdir()
                  if d.is_dir() and not d.name.startswith("_"))


def save_label(save_name: str) -> str:
    """Readable name for a save: the party leader name the GUI wrote to _labels.json in the backup area, otherwise the first 8 characters of the save name"""
    try:
        label = json.loads((BACKUP_ROOT / "_labels.json").read_text(encoding="utf-8")).get(save_name)
        if label:
            return label
    except Exception:
        pass
    return save_name[:8]


def prune(save_name: str, protect: str | None = None) -> int:
    """Keep the newest KEEP snapshots by time and return the number deleted; protect is the just-landed snapshot name, which is not deleted as stale even if the clock rolls back"""
    snaps = snapshots_for(save_name)
    victims = [p for p in snaps[:-KEEP] if p.name != protect] if len(snaps) > KEEP else []
    for v in victims:
        try:
            shutil.rmtree(v)
        except FileNotFoundError:
            pass  # Just moved into the recycle bin by the GUI, not a failure
    if victims:
        log(f"轮转: 删除 {len(victims)} 份旧备份 (保留 {len(snaps) - len(victims)})")
    return len(victims)


def cleanup_stale_tmp() -> int:
    """Clean up half-finished leftovers in the backup area, touching only entries whose mtime is over 1 hour old; return the number cleaned.
    Targets: *.tmp directories and files (including _journal/ and the root), _staging/* (except those referenced by an unfinished journal),
    empty-shell snapshot directories without HonourMode.lsv, and restore journals that reached a terminal state 7 days ago. Runs at daemon startup and once an hour"""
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
    for save_dir in BACKUP_ROOT.glob("*__HonourMode"):  # Empty-shell snapshots (no .lsv): empty ones or those with only a manifest left are deleted, ones with other files are moved to _replaced as evidence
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
    """_replaced keeps only the most recent keep replaced live saves (the backup area is the safety net, this is merely an undo); return the number deleted.
    protect is the one just replaced this time, which is not deleted as stale even if the clock rolls back"""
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
    only = getattr(args, "save", None)  # When the GUI picks one run, back up only that one; otherwise back up all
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
        for note in recover_journal():  # Must run before cleanup_stale_tmp: _staging may still hold the only copy of the old live save
            log(note)
    except Exception as e:  # A recovery failure must not put the daemon into a systemd restart loop; retry on the next patrol
        log(f"错误: 启动复原异常: {e}")
    try:
        cleanup_stale_tmp()
    except Exception as e:  # A cleanup failure must not block daemon startup
        log(f"错误: 启动清理异常: {e}")
    log(f"守护模式启动: 监控 {SAVES_DIR} (每 {args.interval}s 检查, 保留 {KEEP} 份)")
    last_sig: dict[str, tuple[int, float]] = {}
    existed: set[str] = set()
    errors: dict[str, int] = {}
    last_housekeeping = time.monotonic()
    profile_stamp, warned = None, set()  # Reread the profile only when its mtime changes; notify once per run, re-arm after the save disappears
    while True:
        try:
            locked = restore_lock_save()  # The run currently being restored: no alarm, no snapshot
            saves = honour_saves()
            names = {s.name for s in saves}
            for name in existed - names:
                if name == locked or name == restore_lock_save():  # Check the lock again at the decision point; the one read at the top of the loop may already be stale
                    continue
                snaps = snapshots_for(name)
                latest = snaps[-1].name if snaps else "无"
                log(f"⚠⚠⚠ 存档 {name} 已消失(团灭删档或手动删除)! "
                    f"最近备份: {latest} — 打开「荣誉救星」恢复")
                if not notify(tr("{0} 的荣誉存档已消失", save_label(name)),
                              tr("最近备份: {0}。团灭或手动删除都会这样; 退出游戏后打开「荣誉救星」即可恢复。",
                                 latest if snaps else tr("无"))):
                    log("提示: 未安装 notify-send, 无法发系统通知")
            # If the locked run disappears while locked, keep it in existed for now: alarm once the lock is released and it still has not come back
            existed = (names | {locked}) if locked in existed else names
            stamp = PROFILE8.stat().st_mtime_ns if PROFILE8.exists() else None
            if stamp != profile_stamp:  # The profile changed: check whether this run is listed in DisabledSingleSaveSessions
                profile_stamp = stamp
                disabled = set(profile_disabled_sessions())
                for s in saves:
                    listed = s.name.split("__")[0] in disabled
                    if not listed and s.name in warned and not save_honour_off(s / "HonourMode.lsv").get("off"):
                        warned.discard(s.name)  # The profile no longer lists it and the save carries no flag: re-arm, and warn again if it gets listed again
                    if listed and s.name not in warned:
                        warned.add(s.name)
                        _warn_honour_off(s.name, "档案 profile8.lsf 把这一局列进了 DisabledSingleSaveSessions")
            warned &= names  # Re-arm after the save disappears, and warn once more when it reappears (or is restored)
            for s in saves:
                try:
                    sig = folder_signature(s)
                    first = s.name not in last_sig  # First sight (including changes while the daemon was down) also snapshots once; dedup absorbs the unchanged ones
                    if s.name != locked and s.name != restore_lock_save() and (first or sig != last_sig[s.name]):
                        errors.pop(s.name, None)
                        dest = snapshot(s, "启动补拍" if first else "自动")
                        if dest is None:
                            notify(tr("{0} 的自动备份未成功", save_label(s.name)),
                                   tr("存档 {0} 本次快照被放弃(持续写入超时或校验不过); 下次检测到变化时再试。", s.name),
                                   urgency="normal")
                        elif s.name not in warned and save_honour_off(dest / "HonourMode.lsv").get("off"):
                            warned.add(s.name)
                            _warn_honour_off(s.name, "存档内 DisabledSingleSave 为真(已被转为自定义模式)")
                    last_sig[s.name] = sig
                except Exception as e:  # An accident in one run must not drag down the others; notify only on the first occurrence, no popup every round
                    if _log_once(errors, s.name, f"错误: 自动快照异常: {e}") == 1:
                        notify(tr("{0} 的自动备份出错", save_label(s.name)), f"{e}", urgency="normal")
        except Exception as e:
            log(f"错误: 守护循环异常: {e}")
        time.sleep(args.interval)
        if time.monotonic() - last_housekeeping > 3600:  # Hourly: clean leftovers + recover unfinished restores (the daemon finishes what a killed GUI left behind)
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
    """An anticipated problem in the restore flow; caught and rolled back automatically"""


class _Crash(RuntimeError):
    """For tests: simulates power loss or a kill; passes through every except handler, leaving only the journal on disk"""


def restore_lock_path() -> Path:
    return BACKUP_ROOT / "_restore.lock"


def _pid_alive(pid) -> bool:
    """Is the process alive: kill(pid, 0) raising ESRCH means gone, raising EPERM means alive but owned by another user"""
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
    """Remove the lock: only one taken by ourselves, or one whose holder is already gone"""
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
    """Info about a live lock: the holder is alive, the lock is under 24 hours old (a guard against PID reuse), and its journal has not reached a terminal state; otherwise None"""
    try:
        d = json.loads(restore_lock_path().read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(d, dict) or not _pid_alive(d.get("pid")):
        return None
    try:
        since = datetime.fromisoformat(d.get("since") or "")
        if (datetime.now() - since).total_seconds() > 86400:
            return None  # Guard against PID reuse: a restore still alive after more than a day is not credible
    except Exception:
        pass  # Without since, or when it cannot be parsed, only process liveness matters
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
    """The save name the current restore lock belongs to; None when there is no lock or the holder is already gone"""
    d = _lock_info()
    return d.get("save") if d else None


def journal_dir() -> Path:
    return BACKUP_ROOT / "_journal"


def staging_dir() -> Path:
    return BACKUP_ROOT / "_staging"


def write_journal(stamp: str, data: dict) -> None:
    write_json(journal_dir() / f"{stamp}.json", data)


def _drop_staging(staging: Path) -> None:
    """Remove this restore's staging directory; drop _staging as well once it is empty"""
    shutil.rmtree(staging.parent, ignore_errors=True)
    try:
        if staging_dir().exists() and not any(staging_dir().iterdir()):
            staging_dir().rmdir()
    except OSError:
        pass  # Non-empty or no permission is fine: the next cleanup retries; this must not blow up the caller


def load_manifest_state(snap: Path):
    """Return (state, files): ("ok", dict) / ("missing", None) / ("corrupt", None). Corrupt is not the same as missing; callers must distinguish"""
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
    """Read the _manifest.json written when the snapshot landed (only the files dict); None when missing or corrupt"""
    return load_manifest_state(snap)[1]


def verify_snapshot(snap: Path) -> str | None:
    """A full read-only health check of one snapshot: LSPK structural check + file-by-file comparison against the landed manifest; None means intact"""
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
    """Remove "our copy" on the live path: delete only when its contents match the manifest; anything else (the game/Steam wrote something new during the window) must never be deleted,
    it is moved to _replaced/<stamp>-prerollback as evidence"""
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
    """Recovery after a mid-restore failure: put the live save back the way it was before the restore. Returns rolled_back / incomplete
    Which directory is the old live save is decided purely by content (manifest comparison), never guessed from position"""
    dest, staging, replaced = Path(j["dest"]), Path(j["staging"]), Path(j["replaced"])
    live_before = j.get("live_before")
    try:
        if dest.exists() and live_before is not None and verify_tree(dest, live_before) is None:
            return "rolled_back"  # The live save was never touched
        if live_before is None:  # There was no live save before the restore: drop the copy and return to the party-wipe state (the backups remain)
            _clear_dest(dest, j["manifest"], replaced)
            return "rolled_back"
        olds = [p for p in (replaced, staging) if p.exists() and verify_tree(p, live_before) is None]
        if not olds:  # When the old save cannot be found, never touch anything on the live path
            return "incomplete"
        _clear_dest(dest, j["manifest"], replaced)  # Reaching here, dest can only be a new copy that failed verification, but it is still checked by content
        olds[0].rename(dest)
        fsync_path(dest.parent, True)
        if replaced.parent.exists() and not any(replaced.parent.iterdir()):
            replaced.parent.rmdir()  # This restore left no replaced save behind; do not keep an empty directory
        return "rolled_back" if verify_tree(dest, live_before) is None else "incomplete"
    except Exception as e:
        log(f"⚠️ 自动复原遇到问题: {e}")
        return "incomplete"


def recover_journal() -> list[str]:
    """Complete or roll back the last unfinished restore (power loss or a kill). Idempotent, called at daemon and GUI startup. Returns notes about what was done.
    Every decision is by content: whether dest is the new copy or the old live save, whether staging is the new copy or the old live save, whether replaced is the old live save, each compared against its manifest;
    a journal whose phase is still copying never touched a byte of the live save, so cleaning the staging is enough;
    when the lock holder is still alive and is not ourselves, that journal is someone else's restore in progress and is left alone"""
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
            staging.parent.exists() and shutil.rmtree(staging.parent, ignore_errors=True)  # Staging leftover after a crash that happened after the done write
            continue
        info = _lock_info()
        if info and info.get("save") == j["save"] and info.get("pid") != os.getpid():
            continue  # Someone else's restore is still in progress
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
                if dest_is_new:  # The new copy is in place; if the old live save still lies in staging after the exchange, archive it to _replaced
                    if had_live and not replaced.exists() and staging_is_old:
                        replaced.parent.mkdir(parents=True, exist_ok=True)
                        staging.rename(replaced)
                        fsync_path(replaced.parent, True)
                    outcome = "done"
                elif dest_is_old:  # Interrupted before the live save was touched
                    outcome = "aborted"
                elif staging_is_new:  # The new copy is in staging while the live path is empty or holds a bad copy: put it in place (the old save is already in _replaced)
                    _clear_dest(dest, manifest, replaced)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    staging.rename(dest)
                    fsync_path(dest.parent, True)
                    outcome = "done"
                elif had_live and (replaced_is_old or staging_is_old):  # The new copy is gone or broken, the old save is at hand: roll back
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
            notify(tr("{0} 的恢复需要人工处理", label),
                   tr("自动复原失败, 现场存档目录: {0}; 旧存档可能在 {1}", dest, replaced))
    remove_lock()  # Only removes one taken by ourselves or whose holder is already gone
    return notes


def cmd_restore(args):
    if not require_user():
        return 1
    saves = honour_saves()
    chosen_name = getattr(args, "save", None)
    if chosen_name:
        # The GUI passes in the save name owning the selected backup explicitly; when given, that save is written back to, whether or not it exists live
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
    if want is not None:  # Select by directory name (used by the GUI): only names enumerated here are accepted, not paths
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
    # Pre-check: the backup itself must be intact, otherwise not a single byte of the live save is touched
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
        write_lock(target_name, stamp)  # Both the lock and the journal are inside try: even when writing fails, finally removes the lock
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
                # Zero window: from this instant on dest is the new copy and the old live directory sits on the staging path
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
        except Exception as e:  # The restore is already complete and re-verified; failing to write the journal back must not roll it back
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
        tail = {"rolled_back": tr("已回滚到恢复前的存档。"), "aborted": tr("现场存档未改动。")}.get(
            outcome, tr("自动复原未成功, 请打开「荣誉救星」检查。"))
        notify(tr("{0} 的恢复失败", save_label(target_name)), f"{e}。{tail}")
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
    """Read-only health check: structural check + manifest comparison of every snapshot of every save; returns 1 when any one has a problem.
    --write-manifests is its only write: it only backfills manifests for old snapshots that have none and are structurally sound; corrupt ones are reported with ✗ and left alone"""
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
    """Run the rotation cleanup immediately (a read-only pass with a count of 0 still returns 0; the number of deletions is not used as the exit code)"""
    if not require_user():
        return 1
    n = sum(prune(d.name) for d in BACKUP_ROOT.glob("*__HonourMode"))
    if not n:
        print("无需清理")
    return 0


def cmd_honour(args):
    """Read-only: Honour Mode state of every run (in-save flags + the profile disable list)"""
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
