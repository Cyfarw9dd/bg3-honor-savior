# BG3 Honour Savior (bg3-honor-savior)

Save backup for Baldur's Gate 3 Honour Mode: a systemd daemon takes automatic snapshots while the GUI / TUI / CLI front ends share one core. The core depends only on the Python standard library; the daemon does not depend on the GUI, so closing or crashing the GUI never stops automatic backups. Standing rules for agents live in [AGENTS.md](AGENTS.md).

## Running

```bash
python3 savior.py                      # GUI (also in the application menu as "BG3 荣誉救星")
python3 bg3-honour-tui.py              # TUI
python3 bg3-honour-backup.py status    # CLI: status | backup [--save NAME] | list | restore [N] [--save NAME] [--dry-run] | prune | delete --id N | verify [--save NAME] [--write-manifests] | honour | watch
```

Requirements: Python 3.14+ (standard-library `compression.zstd`); the GUI additionally needs PySide6; system notifications need `notify-send`. Daemon status: `systemctl --user status bg3-honour-backup` (the GUI status bar shows it too).
The saves directory is located through Steam's `libraryfolders.vdf` (the library that holds BG3, app 1086940); a Steam that file does not describe, such as a Flatpak install, needs `BG3_SAVES_DIR` set to the `…/Savegames/Story` directory.
The daemon sends a critical system notification when a save disappears (party wipe); a run whose Honour Mode has been switched off (see below) is announced once; a failed automatic snapshot gets a normal notification. Titles carry the party leader's name (from `_labels.json` in the backup area).
`bg3-honour-backup.py honour` lists, read-only, the Honour Mode state of every run (the in-save flag plus the profile's disabled-session list).
The CLI and the TUI are frozen and no longer maintained; the core they share with the daemon and the GUI (`bg3-honour-backup.py`) is still maintained.

## GUI features

The interface and the system notifications are Chinese by default and switch to English under a non-Chinese locale; `BG3_LANG=zh|en` forces a language either way. The strings quoted below are the Chinese originals (what a Chinese locale shows); logs, CLI output and diagnostic text stay Chinese in every language.

- Backup list grouped by run: the group header shows the party leader (read from the save's `LeaderName` attribute, so any script works; falls back to the first 8 characters of the save name), the snapshot count, the space used and the live-save state; a run whose Honour Mode is off gets “⚠ 荣誉模式已关闭” in the header's note column. A single click on the header expands or collapses it (with a short height animation). The most recently active run is expanded with its newest snapshot selected, the other runs start collapsed, and your own expand/collapse choices survive the automatic refresh. Newest first, both within a group and between groups.
- Backup rows: the save's own WebP screenshot as thumbnail plus time / location / size / status / note. Rows whose md5 equals the live save are marked “当前存档” (current save) in the status column; snapshots that were converted to Custom Mode are marked “荣誉已关闭”. The four content columns have fixed widths derived from the font (longest time and status formats), so they do not jump when the list expands or refreshes; the note column takes the rest.
- Detail panel: large screenshot, metadata and a per-backup note (stored in `_notes.json` inside the save's backup directory, never inside the snapshot; the list's note column mirrors it). Notes save themselves: shortly after you stop typing, and immediately when the selection changes, the list refreshes or the window closes — there is no separate save action. Selecting a group header shows that run's summary; the live-save line always follows the run of the selected row.
- Back up now (only the selected run when a row or a header is selected, all runs otherwise) / Restore (blocks while the game runs, `_replaced` recycle bin, per-file verification) / Move to trash / Refresh. Backup and restore run in worker threads, so the window never freezes.
- Both manual and automatic snapshots compare the save's content first: when it matches the run's newest backup no new row is created and only the screenshot is refreshed.
- Tray resident: closing the window hides it to the tray, a single click on the tray icon brings it back, the tray menu quits.
- Status bar: game / daemon state and backup usage; success feedback goes through status-bar messages, only failures open dialogs.
- ☰ menu at the right end of the toolbar (show status bar, about); window size, splitter position and status-bar visibility are remembered (`~/.config/bg3-honor-saviorrc`).
- Placeholder page when there is no save or no backup (Back up now / Refresh); actions are disabled while nothing is selected.
- Refreshes automatically when the window returns to the foreground (from the tray or a window switch) and every 15 seconds while visible; the game / daemon state in the status bar follows.
- After a party wipe the run's group stays (marked “无现场存档, 可恢复重建” — no live save, can be rebuilt) and can be restored directly. The frozen TUI never lists backups once the live save is gone; restore from the GUI.
- Groups you collapsed stay collapsed across refreshes; a note you are still typing is not wiped by the automatic refresh.
- While a restore is running every action is disabled, the window cannot be closed, the app cannot quit and nothing refreshes. The confirmation explains the atomic swap and the automatic rollback; when Steam Cloud is tracking the run it warns to keep local files if Steam reports a conflict and, after a wipe restore, to play offline and make a new save before going online. Failures show the core's log tail, including the rollback result.
- ☰ menu “校验所有备份…” (verify all backups): structural check plus manifest comparison for every snapshot, reported in a non-modal dialog.
- The last remaining backup of a run that no longer has a live save cannot be moved to the trash.

## Save safety

Goal: the tool itself can never be the cause of a lost or corrupted save. To that end:

- **The live save is never written in place.** The only removal is a `rename` into `_replaced/` on the same filesystem (a btrfs subvolume), so the save directory is complete at every instant.
- **Snapshot**: wait for the save to stabilise → copy to `.tmp` → LSPK structural check plus confirmation that the save was not written during the copy → write `_manifest.json` (per-file md5) → fsync → atomic rename. Any failed step discards the copy and leaves nothing behind.
- **Restore**: verify the backup first (structure plus manifest) and touch nothing if it fails → copy to `_staging/` (same filesystem) and verify every file → write `_journal/` → atomic swap with `renameat2(RENAME_EXCHANGE)` (two renames as fallback) → archive the previous live save into `_replaced/<microsecond stamp>/` → re-verify every file. **Any failure rolls back automatically** and raises a system notification.
- **Crash recovery**: a `_journal/` left behind by a power loss or a kill is completed or rolled back automatically the next time the daemon or the GUI starts (the daemon recovers first, then cleans, and sweeps hourly) and reports what it did. `_restore.lock` keeps the daemon from alarming or snapshotting during a restore, and a restore still running in another process is never touched.
- **Move aside, never delete**: a live-path directory whose content does not match the tool's manifest (the game or Steam wrote something in the window) is never rmtree'd; it is moved whole to `_replaced/<stamp>-prerollback/` as evidence.
- **Concurrency**: the GUI and the daemon snapshotting in the same second never delete each other's staging and exactly one snapshot lands; two restores are mutually exclusive; a clock set backwards never makes pruning delete the live save that was just replaced.
- **Fool proofing**: running as root refuses every write, including GUI startup; `_replaced` keeps the latest 20 entries; stale `.tmp`, `_staging` and empty-shell directories are cleaned automatically while staging referenced by an unfinished journal is left alone; notes and labels are written atomically, and a file that fails to parse or whose top level is not an object is renamed as evidence instead of being silently emptied; the last backup of a wiped run cannot be deleted (checked on disk; junk directories do not count).
- **Verifiable**: `verify` is a read-only health check of every snapshot (a corrupt manifest reports ✗; `--write-manifests` only fills in snapshots that have none); `python3 -m unittest discover tests` validates the invariants above with crash injection, concurrency and GUI stress.

Outside the tool's control: Steam Cloud (after a wipe restore, set Steam offline before restoring, make a new save in game, then go online — if the restored save is the very version last uploaded, Steam may apply the cloud state without a dialog [inferred]; if a conflict dialog appears, keep the local files), hardware and power loss, deleting the backup area or emptying the trash by hand, and the game's own save behaviour. The frozen TUI's `d` key and the CLI's `delete` bypass the last-backup protection; delete from the GUI.

## Where Honour Mode lives

Whether Honour Mode is still in effect is decided by **two flags** (decoded and verified on this machine, see `docs/lsv-format.md`): `DisabledSingleSave` / `DishonorDifficultySelection` inside the save's `meta.lsf`, and the `DisabledSingleSaveSessions` list (session GUIDs) in the player profile `profile8.lsf`. Choosing "continue in Custom Mode" after a wipe changes both (inferred; consistent with the community tools).

- **Restoring a pre-wipe snapshot** restores the in-save flag together with the whole `.lsv`, so the honour rules come back; the GUID in the profile is **not touched** (no revive feature yet). If the game still treats the run as Custom Mode after a restore, the profile needs separate handling.
- The tool can **see** both: the daemon notifies once when the profile lists the run or when a fresh snapshot carries `DisabledSingleSave` true; the GUI marks it in the group header, the status column and the detail pane.
- Turn Steam Cloud off before restoring (both the profile and the save are inside its sync scope).

## Shortcuts

F5 refresh · Ctrl+B back up now · Ctrl+R restore selected · Del move to trash · single click on a group header expand/collapse · double click a row = restore (Ctrl+B / Ctrl+R are primary; the single keys B / R still work)

## Architecture

```
bg3-honour-backup.py      core: snapshot / restore / rotation / watch daemon + CLI (single source of truth for CLI, daemon, TUI and GUI)
bg3_i18n.py               locale-aware UI text: Chinese source strings, EN dict; BG3_LANG (zh|en) forces a language
bg3-save-inspect.py       .lsv unpacker (LSPK v18 + LZ4/zstd) and read-only LSF decoder; format facts in docs/lsv-format.md
bg3-honour-tui.py         curses TUI (frozen, Chinese only)
savior.py                 PySide6 GUI
smoke_test.py             GUI smoke test
tests/test_core.py        unit tests for the core's safety invariants (temp dirs, crash injection, concurrency; never touches real saves)
tests/test_gui.py         GUI tests (offscreen: busy guards, note auto-save and retention, collapse memory, delete guard, thread-lifetime stress)
tests/test_i18n.py        i18n tests: detection, tr() behaviour, EN-dict coverage of every tr() key, an English render of the window
docs/lsv-format.md        format reference: LSPK header, file table, compression, LSF v7, honour flags
~/bin/bg3-*.py            symlinks to the scripts above, for calling them from a terminal
~/.config/systemd/user/bg3-honour-backup.service
                          the daemon unit; ExecStart runs bg3-honour-backup.py watch from this directory
~/.local/share/applications/bg3-honor-savior.desktop
                          application-menu entry, launches savior.py
~/backups/bg3-honour/     snapshot data: <save name>/<timestamp>/ and <save name>/_notes.json; the root also holds _labels.json (save name → party leader, used by notifications) and the _replaced/ recycle bin
```

The TUI and the GUI load the core (module name `bk`) and the inspector (`bki`) with importlib from the same directory; core logic is never copied.

Every snapshot directory contains `_manifest.json` (per-file md5, checked before a restore). Everything auxiliary in the backup-area root starts with `_` and is excluded whenever snapshots are enumerated: `_replaced/` (replaced live saves, latest 20 kept), `_journal/` (restore journal), `_staging/` (restore staging), `_restore.lock` (restore lock) and `_labels.json` (save name → party leader, used by notifications).

## Testing

```bash
python3 -m unittest discover tests     # core (crash injection, concurrency, locks) + GUI (offscreen, thread stress); about 10 s
python3 smoke_test.py     # real rendering: the window flashes briefly, reads the real backups, saves screenshot.png
```

The offscreen platform combined with `QT_QPA_PLATFORMTHEME=kde` segfaults; do not run it headless.

## Roadmap

- [ ] Decide on a Windows build (when the need for a single exe appears: Go+miqt or C++, with this GUI frozen as the UX spec)
