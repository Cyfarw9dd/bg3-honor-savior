# AGENTS.md

BG3 荣誉模式存档备份工具。用户视角的运行方式、功能与目录布局见 [README.md](README.md); 本文件只放每次会话都要遵守的常设规则。

## 这是生产代码

- systemd 守护 `bg3-honour-backup.service` 直接运行本目录的 `bg3-honour-backup.py watch`, `~/bin/bg3-*.py` 是指回本目录的符号链接。改核心文件会在守护下次重启时生效, 并同时作用于 CLI、TUI、GUI。
- 路径是本机专属: `SAVES_DIR` 硬编码为 Steam Proton 前缀, `BACKUP_ROOT` 为 `~/backups/bg3-honour`。
- 本目录已纳入 git 版本控制(`__pycache__/`、`.zcode/`、`out/` 不入库); 改核心文件前先确认改动范围, 大改前先提交快照。

## 代码归属

- `bg3-honour-backup.py` 是唯一事实源: 快照、恢复、轮转、守护循环、游戏进程检测只在这里改。`savior.py` 与 `bg3-honour-tui.py` 通过 importlib 加载它(模块名 `bk`)并替换 `bk.log` 收集日志; 前端只做展示与交互。
- `.lsv` 解包(`lz4_decode`、`cjk_strings`)归 `bg3-save-inspect.py`, 格式事实见 [docs/lsv-format.md](docs/lsv-format.md)。`_peek`/`analyze` 目前在前端各有一份拷贝; 新增解析逻辑放进 `bg3-save-inspect.py`, 不要再加第三份。
- `.lsv` 结构校验(`verify_lsv`)、只解指定条目(`peek_entries`)、LSF v7 只读解码(`read_lsf`)、荣誉状态(`save_honour_state` / `profile_disabled_sessions`)都归 `bg3-save-inspect.py`; 核心经 importlib 加载它(`inspector()`)做快照后校验(`lsv_error`, 测试可注入 `_VERIFY_LSV`)与荣誉状态读取, 加载不了时跳过而不是拒绝正常快照. GUI 的 `_peek` 只调 `bki.peek_entries`, 不再自己解包.
- 角色名读 `meta.lsf` 的 `LeaderName`(LSF 正经解码), "第一串 CJK"只作解码失败时的退路. 荣誉模式被关闭 = 存档内 `DisabledSingleSave` 为真或 `DishonorDifficultySelection` 非零 GUID, 或 `PROFILE8`(`profile8.lsf`)的 `DisabledSingleSaveSessions` 列了这局的 session GUID; 守护每局只通知一次, 档案不再列它且存档内无标记时重新武装. 工具不写 `profile8.lsf`(复活功能未实现).
- 核心、TUI、解包器只用标准库; PySide6 只出现在 `savior.py`。不引入第三方依赖。
- 注释、日志、UI 文案用中文, 标识符用英文; 引号风格跟随所在文件(核心/TUI/解包器单引号, `savior.py` 双引号)。提交信息用英文, 遵循 Conventional Commits。

## 存档安全不变量

改 `bg3-honour-backup.py` 时以下行为必须保持:

- 只处理 `Story/` 下 `*__HonourMode` 文件夹; 备份区里 `_` 开头的条目(`_replaced/`、`_notes.json`、`_labels.json`、`_journal/`、`_staging/`、`_restore.lock`; 快照目录内的 `_manifest.json` 也不是存档内容, 恢复时不复制)不是快照, 枚举快照时必须排除。
- 快照先等存档稳定(1.5s 内大小与 mtime 不变), 写入 `.tmp` 后再原子改名; 中断不得留下会被当作有效备份的目录。
- 恢复前游戏必须已退出(检查两次: 开始前与交换前). 现场存档永远不被原地写入: 备份先复制到 `_staging/`(同一文件系统)逐文件核对, 写 `_journal/` 后以 `renameat2(RENAME_EXCHANGE)` 原子交换(不支持时退化为两次 rename), 旧现场目录进 `_replaced/<微秒戳>/`, 再复核全部文件; 任一步失败用 `rollback_restore` 回滚并发系统通知. `_replaced` 是唯一的回收站, 任何对现场存档的覆盖都必须经过它.
- `recover_journal` 在守护与 GUI 启动时按磁盘上的内容(清单比对, 不靠位置猜)完成或回滚未竟的恢复; 日志阶段停在 `copying` 的只需清理暂存.
- 快照复制后必须过 LSPK 结构校验且复制期间签名未变, 写 `_manifest.json`, fsync 文件与目录后再原子改名; 不过就 `rmtree` 掉 `.tmp` 并返回 None.
- 恢复期间写 `_restore.lock`; `watch` 对上锁的那一局不报警不快照, 但解锁后仍缺失要补报警.
- GUI 不得把没有现场存档的那一局的最后一份备份移到回收站(实时看盘, 不信缓存; 杂项目录不算备份); 所有写入口(含 GUI 启动、verify --write-manifests、delete、prune)在 root 下拒绝.
- 对现场路径上的目录 rmtree 之前必须 `verify_tree` 证明它是工具写入的副本; 内容不符只能 rename 进 `_replaced/<戳>-prerollback/` 留证.
- 守护启动顺序固定: `recover_journal()` 先于 `cleanup_stale_tmp()`; 清理不得碰未完结日志引用的 `_staging/<戳>`.
- 两个进程/线程同时快照: `.tmp` 名每次唯一, rename 前复核 dest, 对方已落地的快照只在 `verify_snapshot` 通过时才算结果.
- GUI 的 QThread 引用只能在 `finished` 之后放手; 在 done 槽里放手会在负载下 qFatal.
- 守护里同一问题只记一次日志(`_log_once`)、只通知一次; 一局的异常不能影响其它局.
- 附属 JSON 顶层必须是对象, 否则改名留证; 清单损坏不等于缺失, 不补写、不背书.
- 删除只允许轮转(`prune`)和用户确认后的单份删除; 永远不直接删除现场存档。

## 验证

- `python3 bg3-honour-backup.py status` 与 `list` 只读, 可随时运行; 恢复先用 `restore --dry-run` 演示。
- `python3 smoke_test.py` 真实构建 GUI(窗口会短暂弹出)并读取真实备份数据, 要求至少有一份备份。offscreen 平台与 `QT_QPA_PLATFORMTHEME=kde` 的组合会段错误, 不要在 headless 下跑。
- 改核心后跑 `python3 -m unittest discover tests`: 核心用例覆盖快照校验/丢弃、同秒并发快照、恢复(正常/团灭/坏备份/清单损坏)、多断点崩溃注入与日志恢复、复核失败回滚、未知内容只挪不删、锁语义(活锁/死锁/日志写失败不漏锁/别人的恢复不碰)、守护首见补拍/单局异常隔离/尊重锁、`_replaced` 上限与时钟回拨保护、残留清理、篡改检测、畸形 LSPK 样本; GUI 用例覆盖忙碌守卫矩阵、备注保留、收起记忆、删除守卫实时复核、非 dict JSON、刷新异常安全、复原失败不挡启动、30 次恢复的线程压力. 不碰真实存档与备份区.
- `python3 bg3-honour-backup.py verify` 只读体检全部快照(结构 + 清单); `--write-manifests` 是它唯一的写操作, 只给结构完好且无清单的旧快照补清单.
- 改恢复/快照流水线后必须做一次真实启动的冒烟(`python3 savior.py` 活着)——`import savior` 式的冒烟看不见模块尾部定义顺序的问题.
- 大文件(如 savior.py)分段读并核对 `totalLines`: 读取工具会静默截断; `apply_patch` 的纯新增 hunk 必须带上下文行, 否则会被贴到文件末尾.

## 文档规则

- 一个事实一个归属: README 写用户视角(运行、功能、布局), AGENTS.md 写常设规则, 模块 docstring 写该模块的用法与契约, `docs/` 写从代码里看不出来的外部格式事实(每条带 已证实 / 推断 / 未核查 标注); 别处只链接, 不复述。
- 只写当前状态。历史、过程和实现进度注记(“已实现”“未来将”)不进文档; 计划只放 README 的 Roadmap。
- 一段一个物理行, 靠编辑器软换行; 代码、表格、列表保持自身格式。
- 修改本文件时保持每条自包含、一两行、链接归属; 清晰度不受影响就压缩。
