# AGENTS.md

BG3 Honour Mode save backup tool. How to run it, what it does and where things live are in [README.md](README.md); this file only holds standing rules that apply to every session.

## This is production code

- The systemd daemon `bg3-honour-backup.service` runs `bg3-honour-backup.py watch` from this directory directly, and `~/bin/bg3-*.py` are symlinks back to it. Changes to core files take effect the next time the daemon restarts and apply to the CLI, TUI and GUI at once.
- `SAVES_DIR` is resolved once at import by `_saves_dir` in the core (`BG3_SAVES_DIR` env > the Steam library whose `libraryfolders.vdf` lists app 1086940 > `~/.local/share/Steam`), `PROFILE8` derives from it and `BACKUP_ROOT` is `~/backups/bg3-honour`; no other file may hard-code a machine path (tests derive from `SAVES_DIR` or pass `home`/`vdf` explicitly).
- The directory is under git (`__pycache__/`, `.zcode/`, `out/` and `screenshot.png` are not tracked). Confirm the scope before touching a core file and commit a snapshot before large changes.

## Code ownership

- `bg3-honour-backup.py` is the single source of truth: snapshots, restores, rotation, the daemon loop and game-process detection are only changed here. `savior.py` and `bg3-honour-tui.py` load it with importlib (module name `bk`) and replace `bk.log` to collect logs; front ends only display and interact.
- `.lsv` unpacking (`lz4_decode`, `cjk_strings`) belongs to `bg3-save-inspect.py`; format facts are in [docs/lsv-format.md](docs/lsv-format.md). `_peek`/`analyze` currently exist as one copy per front end; new parsing logic goes into `bg3-save-inspect.py`, never a third copy.
- The `.lsv` structural check (`verify_lsv`), extracting selected entries (`peek_entries`), the read-only LSF v7 decoder (`read_lsf`) and the Honour Mode state (`save_honour_state` / `profile_disabled_sessions`) all belong to `bg3-save-inspect.py`. The core loads it with importlib (`inspector()`) for the post-snapshot check (`lsv_error`; tests may inject `_VERIFY_LSV`) and for reading Honour Mode state, and skips those steps rather than rejecting a healthy snapshot when it cannot be loaded. The GUI's `_peek` only calls `bki.peek_entries` and no longer unpacks by itself.
- The party leader's name comes from `LeaderName` in `meta.lsf` (a real LSF decode); "the first CJK string" is only the fallback when decoding fails. Honour Mode is off when `DisabledSingleSave` is true or `DishonorDifficultySelection` is a non-zero GUID inside the save, or when `DisabledSingleSaveSessions` in `PROFILE8` (`profile8.lsf`) lists the run's session GUID. The daemon notifies once per run and re-arms when the profile no longer lists it and the save carries no flag. The tool never writes `profile8.lsf` (no revive feature yet).
- The core, the TUI and the inspector use only the standard library; PySide6 appears only in `savior.py`. No third-party dependencies.
- `bg3_i18n.py` is the single translation home: `EN` maps the exact Chinese source strings (including `{0}` placeholders) to English. The core loads it by file path and registers it in `sys.modules` (one instance everywhere; `savior.py` uses `tr = bk.tr`), degrading to a passthrough when the module is missing. `tests/test_i18n.py` fails when a `tr()` key in the code has no EN entry or a value loses a placeholder — add the entry, never sidestep the test; the test files force zh so their Chinese assertions hold on any host locale.
- Documentation (README, this file, `docs/`) is written in English. Comments and docstrings are English; UI text, dialogs and system notifications are Chinese source strings rendered through `bg3_i18n.tr` (English under a non-Chinese locale, `BG3_LANG` forces zh/en; logs, CLI output and diagnostic text are never translated); identifiers are English; quote style follows the file (single quotes in the core, TUI and inspector, double quotes in `savior.py`). Commit messages are English and follow Conventional Commits.

## Save safety invariants

When changing `bg3-honour-backup.py` the following must hold:

- Only `*__HonourMode` folders under `Story/` are processed. Entries starting with `_` in the backup area (`_replaced/`, `_notes.json`, `_labels.json`, `_journal/`, `_staging/`, `_restore.lock`; also `_manifest.json` inside a snapshot directory, which is not save content and is not copied on restore) are not snapshots and must be excluded whenever snapshots are enumerated.
- A snapshot first waits for the save to stabilise (size and mtime unchanged for 1.5 s), is written to `.tmp` and only then renamed atomically; an interruption must never leave a directory that would pass for a valid backup.
- The game must have exited before a restore (checked twice: at the start and right before the swap). The live save is never written in place: the backup is copied to `_staging/` (same filesystem) and verified file by file, `_journal/` is written, then the swap happens atomically with `renameat2(RENAME_EXCHANGE)` (two renames as fallback), the previous live directory goes to `_replaced/<microsecond stamp>/`, and every file is re-verified. Any failure rolls back through `rollback_restore` and raises a system notification. `_replaced` is the only recycle bin; every overwrite of the live save goes through it.
- `recover_journal` completes or rolls back an interrupted restore at daemon and GUI startup by inspecting what is on disk (manifest comparison, never by position); a journal still in the `copying` phase only needs its staging cleaned.
- After copying, a snapshot must pass the LSPK structural check and the signature must be unchanged; `_manifest.json` is written, files and directories are fsynced, then the atomic rename happens. Otherwise the `.tmp` copy is removed and `None` is returned.
- `_restore.lock` is written for the duration of a restore; `watch` neither alarms nor snapshots the locked run, but a save still missing after the lock is released must be reported.
- The GUI must never move the last backup of a run without a live save to the trash (checked on disk, not from the cache; junk directories do not count); every write entry point (including GUI startup, `verify --write-manifests`, `delete`, `prune`) refuses to run as root.
- Before rmtree'ing a directory on the live path, `verify_tree` must prove it is the tool's own copy; anything else may only be renamed into `_replaced/<stamp>-prerollback/` as evidence.
- Daemon start order is fixed: `recover_journal()` before `cleanup_stale_tmp()`; cleanup must never touch `_staging/<stamp>` referenced by an unfinished journal.
- Two processes snapshotting at once: `.tmp` names are unique per call, `dest` is re-checked right before the rename, and a snapshot the other side already landed only counts as the result when `verify_snapshot` passes.
- The GUI releases its QThread reference only after `finished`; releasing it in the `done` slot qFatal's under load.
- In the daemon the same problem is logged once (`_log_once`) and notified once; an exception in one run must not affect the others.
- Auxiliary JSON files must have an object at the top level, otherwise they are renamed as evidence; a corrupt manifest is not the same as a missing one — it is neither rewritten nor vouched for.
- Deletion is only allowed through rotation (`prune`) and a user-confirmed single delete; the live save is never deleted directly.

## Verification

- `python3 bg3-honour-backup.py status` and `list` are read-only and can be run at any time; demonstrate a restore with `restore --dry-run` first.
- `python3 smoke_test.py` builds the real GUI (the window flashes briefly) and reads the real backups; it needs at least one backup. The offscreen platform combined with `QT_QPA_PLATFORMTHEME=kde` segfaults; do not run it headless.
- After changing the core run `python3 -m unittest discover tests`: the core cases cover snapshot validation and discard, same-second concurrent snapshots, restores (normal, wiped run, bad backup, corrupt manifest), crash injection at several points with journal recovery, rollback when the post-check fails, unknown live content being moved aside rather than deleted, lock semantics (live lock, dead lock, journal write failure, a foreign restore in progress), the daemon's first-sight snapshot, per-run error isolation and lock handling, the `_replaced` cap and clock-rollback protection, stale cleanup, tamper detection and malformed LSPK samples; the GUI cases cover the busy-guard matrix, note retention, collapse memory, the on-disk delete guard, non-dict JSON, refresh exception safety, startup surviving a failed recovery and a 30x restore thread stress run; the i18n cases cover language detection, `tr()` behaviour, EN-dict coverage of every `tr()` key and an English render of the window. They never touch real saves or the backup area.
- `python3 bg3-honour-backup.py verify` is a read-only health check of every snapshot (structure plus manifest); `--write-manifests` is its only write and only adds manifests to old snapshots that are structurally sound and have none.
- After changing the restore or snapshot pipeline, do one real-launch smoke run (`python3 savior.py` stays alive) — an `import savior` style smoke test cannot see definition-order problems at the end of the module.
- Read large files (such as savior.py) in chunks and check `totalLines`: the read tool truncates silently. A pure-addition `apply_patch` hunk must carry context lines, otherwise it is appended to the end of the file.

## Documentation rules

- One fact, one home: README holds the user's view (running, features, layout), AGENTS.md holds standing rules, module docstrings hold that module's usage and contract, and `docs/` holds external format facts that cannot be seen from the code (each labelled Verified / Inferred / Unchecked). Everywhere else only link, never restate.
- Describe the current state only. History, process and progress notes ("implemented", "will in future") do not belong in documentation; plans go only into the README Roadmap.
- One paragraph per physical line, relying on the editor's soft wrap; code, tables and lists keep their own format.
- When editing this file keep every bullet self-contained in one or two lines with a link to its home; compress where clarity allows.
