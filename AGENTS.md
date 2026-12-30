# AGENTS.md

BG3 荣誉模式存档备份工具。用户视角的运行方式、功能与目录布局见 [README.md](README.md); 本文件只放每次会话都要遵守的常设规则。

## 这是生产代码

- systemd 守护 `bg3-honour-backup.service` 直接运行本目录的 `bg3-honour-backup.py watch`, `~/bin/bg3-*.py` 是指回本目录的符号链接。改核心文件会在守护下次重启时生效, 并同时作用于 CLI、TUI、GUI。
- 路径是本机专属: `SAVES_DIR` 硬编码为 Steam Proton 前缀, `BACKUP_ROOT` 为 `~/backups/bg3-honour`。
- 本目录已纳入 git 版本控制(`__pycache__/`、`.zcode/`、`out/` 不入库); 改核心文件前先确认改动范围, 大改前先提交快照。

## 代码归属

- `bg3-honour-backup.py` 是唯一事实源: 快照、恢复、轮转、守护循环、游戏进程检测只在这里改。`savior.py` 与 `bg3-honour-tui.py` 通过 importlib 加载它(模块名 `bk`)并替换 `bk.log` 收集日志; 前端只做展示与交互。
- `.lsv` 解包(`lz4_decode`、`cjk_strings`)归 `bg3-save-inspect.py`, 格式事实见 [docs/lsv-format.md](docs/lsv-format.md)。`_peek`/`analyze` 目前在前端各有一份拷贝; 新增解析逻辑放进 `bg3-save-inspect.py`, 不要再加第三份。
- 核心、TUI、解包器只用标准库; PySide6 只出现在 `savior.py`。不引入第三方依赖。
- 注释、日志、UI 文案用中文, 标识符用英文; 引号风格跟随所在文件(核心/TUI/解包器单引号, `savior.py` 双引号)。提交信息用英文, 遵循 Conventional Commits。

## 存档安全不变量

改 `bg3-honour-backup.py` 时以下行为必须保持:

- 只处理 `Story/` 下 `*__HonourMode` 文件夹; 备份区里 `_` 开头的条目(`_replaced/`、`_notes.json`、`_labels.json`)不是快照, 枚举快照时必须排除。
- 快照先等存档稳定(1.5s 内大小与 mtime 不变), 写入 `.tmp` 后再原子改名; 中断不得留下会被当作有效备份的目录。
- 恢复前游戏必须已退出; 现有存档先移入 `_replaced/<时间戳>/` 再复制, 完成后比对 md5。`_replaced` 是唯一的回收站, 任何对现场存档的覆盖都必须经过它。
- 删除只允许轮转(`prune`)和用户确认后的单份删除; 永远不直接删除现场存档。

## 验证

- `python3 bg3-honour-backup.py status` 与 `list` 只读, 可随时运行; 恢复先用 `restore --dry-run` 演示。
- `python3 smoke_test.py` 真实构建 GUI(窗口会短暂弹出)并读取真实备份数据, 要求至少有一份备份。offscreen 平台与 `QT_QPA_PLATFORMTHEME=kde` 的组合会段错误, 不要在 headless 下跑。
- 没有单元测试; 核心改动靠 `status`/`list`/`--dry-run` 加守护日志(`journalctl --user -u bg3-honour-backup`)核对。

## 文档规则

- 一个事实一个归属: README 写用户视角(运行、功能、布局), AGENTS.md 写常设规则, 模块 docstring 写该模块的用法与契约, `docs/` 写从代码里看不出来的外部格式事实(每条带 已证实 / 推断 / 未核查 标注); 别处只链接, 不复述。
- 只写当前状态。历史、过程和实现进度注记(“已实现”“未来将”)不进文档; 计划只放 README 的 Roadmap。
- 一段一个物理行, 靠编辑器软换行; 代码、表格、列表保持自身格式。
- 修改本文件时保持每条自包含、一两行、链接归属; 清晰度不受影响就压缩。
