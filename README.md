# BG3 荣誉救星 (bg3-honor-savior)

博德之门 3 荣誉模式存档备份: systemd 守护自动快照, GUI / TUI / CLI 三套前端共用同一份核心逻辑。核心只依赖 Python 标准库; 守护不依赖 GUI, GUI 关掉或崩掉不影响自动备份。面向 agent 的规则见 [AGENTS.md](AGENTS.md)。

## 运行

```bash
python3 savior.py                      # GUI(应用菜单里也有「BG3 荣誉救星」)
python3 bg3-honour-tui.py              # TUI
python3 bg3-honour-backup.py status    # CLI: status | backup [--save 存档名] | list | restore [N] [--save 存档名] [--dry-run] | prune | delete --id N | verify [--save 存档名] [--write-manifests] | honour | watch
```

依赖: Python 3.14+(标准库 `compression.zstd`); GUI 另需 PySide6; 系统通知需要 `notify-send`。守护状态: `systemctl --user status bg3-honour-backup`(GUI 状态栏也会显示)。
守护检测到存档消失(团灭删档)时发 critical 系统通知; 某一局的荣誉模式被关闭(见下节)也只通知一次; 自动快照失败发普通通知。标题带主控角色名(来自备份区的 `_labels.json`)。
`bg3-honour-backup.py honour` 只读列出每一局的荣誉模式状态(存档内标记 + 档案禁用列表)。
CLI 与 TUI 已冻结, 不再维护; 它们与守护、GUI 共用的核心(`bg3-honour-backup.py`)仍在维护。

## GUI 功能

- 备份列表按局分组: 组头是主控角色名(读存档内 `LeaderName` 属性, 任何文字都能取; 读不到时用存档名前 8 位)+ 份数 + 占用 + 现场存档状态, 这一局荣誉模式被关闭时追加「⚠ 荣誉模式已关闭」, 单击组头展开/收起; 最近活动的一局默认展开并选中其最新一份, 其余收起, 你手动改过的展开状态在自动刷新后保持; 组内与组间都新的在前
- 备份行: 存档自带 WebP 截图缩略图 + 时间/地点/大小/状态/备注, 与现场存档 md5 相同的行标“当前存档”并加粗, 快照里已被转为自定义模式的行标「荣誉已关闭」
- 详情面板: 大截图 + 元信息 + 每备份备注(存各存档目录下的 `_notes.json`, 不污染快照本体; 列表的备注列同步显示); 选中组头时显示该局摘要, 现场存档一行始终跟随所选行所属的局
- 立即备份(选中备份行或组头时只备份那一局, 没选中则备份全部) / 恢复(游戏运行拦截 + `_replaced` 回收站 + 逐文件校验) / 移到回收站 / 刷新; 备份与恢复都在工作线程里跑, 窗口不卡
- 立即备份与守护自动快照都会先比对存档内容: 与该存档最近一份备份相同就不新建行, 只把截图换成最新的
- 托盘常驻: 关窗收进托盘, 单击托盘图标恢复显示, 托盘菜单退出
- 状态栏常驻游戏/守护状态与备份占用; 操作成功的反馈走状态栏消息, 失败才弹框
- 工具栏右侧 ☰ 菜单(显示状态栏、关于); 记住窗口大小、分割条与状态栏显隐(`~/.config/bg3-honor-saviorrc`)
- 无存档或无备份时列表区显示占位页(立即备份 / 刷新), 无选中行时对应动作禁用
- 回到前台(从托盘点回、切回窗口)自动刷新, 显示期间每 15 秒刷新一次, 状态栏的游戏 / 守护状态跟着更新
- 某一局团灭后它的组仍在(标“无现场存档, 可恢复重建”), 可直接恢复重建; TUI 已冻结, 不从备份区建行, 团灭后请在 GUI 恢复
- 用户收起的组在自动刷新后仍收起; 正在输入、尚未保存的备注不会被自动刷新冲掉
- 恢复进行中动作全禁用、不关窗不退出、不自动刷新; 确认框说明原子替换与自动回滚; Steam Cloud 在追踪这局存档时提示「冲突选本地文件, 团灭后恢复建议先离线进游戏做一次新保存再联网」; 失败时把核心日志摊开(含回滚结果)
- ☰ 菜单「校验所有备份…」: 对每份快照做结构校验 + 清单比对, 结果非模态弹出
- 不允许把「已经没有现场存档的那一局」仅存的最后一份备份移到回收站

## 存档安全

目标: 工具本身永远不可能成为存档丢失或损坏的原因. 为此:

- **现场存档从不被原地写入**; 唯一的移除是同一文件系统(btrfs 子卷)内的 `rename` 进 `_replaced/`, 任何时刻存档目录都是完整的
- **快照**: 等存档稳定 → 复制到 `.tmp` → LSPK 结构校验 + 复制期间未再写入 → 写 `_manifest.json`(逐文件 md5) → fsync → 原子改名; 任一步不过就丢弃, 不留残骸
- **恢复**: 先校验备份(结构 + 清单), 不过则一个字节都不碰现场 → 复制到 `_staging/`(同一文件系统)并逐文件核对 → 写 `_journal/` → `renameat2(RENAME_EXCHANGE)` 原子交换(不支持时退化为两次 rename) → 旧现场归档进 `_replaced/<微秒戳>/` → 复核全部文件; **任何一步失败自动回滚**并发系统通知
- **中断恢复**: 断电/被杀留下的 `_journal/` 由守护或 GUI 启动时自动完成或回滚(守护启动时先复原再清残留, 之后每小时再巡一遍), 并告知结果; `_restore.lock` 让守护在恢复期间不报警、不快照, 别人正在进行的恢复不会被碰
- **只挪不删**: 现场路径上内容与工具清单不符的目录(游戏或 Steam 在窗口里写了东西)绝不 rmtree, 整个挪到 `_replaced/<戳>-prerollback/` 留证
- **并发**: GUI 与守护同一秒各拍一份快照不会互删暂存, 恰好落地一份; 两个恢复互斥; 时钟回拨不会把刚替换下来的现场当旧货删
- **防呆**: root 运行拒绝一切写操作(含 GUI 启动); `_replaced` 保留最近 20 次; 陈旧 `.tmp`/`_staging`/空壳目录自动清理, 未完结日志引用的暂存不碰; 备注与标签文件原子写, 解析失败或顶层不是对象都改名留证而不静默清空; 团灭局的最后一份备份不可删(实时看盘, 杂项目录不算备份)
- **可验证**: `verify` 只读体检全部快照(清单损坏报 ✗, `--write-manifests` 只给没有清单的补写); `python3 -m unittest discover tests` 用崩溃注入、并发与 GUI 压力验证以上不变量

工具之外、无法控制的: Steam 云同步(团灭后恢复: 恢复前把 Steam 切离线, 进游戏先做一次新保存再联网——若恢复的正是上次上传云端的那份, Steam 可能不弹框直接应用云端状态[推测]; 平时若弹冲突请选本地文件)、硬件与断电、手动删除备份区或清空回收站、游戏自身的存档行为. 冻结的 TUI 的 d 键与 CLI 的 `delete` 不经过核心的最后一份保护, 删除请在 GUI 做.

## 荣誉模式的状态在哪

荣誉模式是否还有效由**两处标记**决定(本机已解码核实, 详见 `docs/lsv-format.md`):存档包内 `meta.lsf` 的 `DisabledSingleSave` / `DishonorDifficultySelection`, 和玩家档案 `profile8.lsf` 的 `DisabledSingleSaveSessions` 列表(session GUID)。团灭后选「以自定义模式继续」, 游戏会改这两处(推断, 与社区工具一致)。

- **恢复一份团灭前的快照**: 存档侧标记随整个 `.lsv` 一起还原, 荣誉规则回来; 档案侧那条 GUID **不处理**(复活功能未实现)——所以恢复后若游戏仍把这一局当自定义模式, 需要另行处理档案
- 工具能**看见**两处: 守护在档案把这局列进禁用列表、或新快照里 `DisabledSingleSave` 为真时各发一次通知; GUI 组头/状态列/详情面板都有标记
- 恢复前关 Steam Cloud(档案与存档都在它的同步范围内)

## 快捷键

F5 刷新 · Ctrl+B 立即备份 · Ctrl+R 恢复选中 · Del 移到回收站 · 单击组头 展开/收起 · 双击备份行 = 恢复(Ctrl+B / Ctrl+R 为主, 单键 B / R 仍可用)

## 架构

```
bg3-honour-backup.py      核心: 快照 / 恢复 / 轮转 / watch 守护 + CLI(CLI、守护、TUI、GUI 共用的单一事实源)
bg3-save-inspect.py       .lsv 解包(LSPK v18 + LZ4/zstd), 格式见 docs/lsv-format.md
bg3-honour-tui.py         curses TUI
savior.py                 PySide6 GUI
smoke_test.py             GUI 冒烟测试
tests/test_core.py          核心安全不变量的单元测试(临时目录 + 崩溃注入 + 并发, 不碰真实存档)
tests/test_gui.py           GUI 测试(offscreen; 忙碌守卫、备注保留、收起记忆、删除守卫、线程生命周期压力)
docs/lsv-format.md        .lsv 格式参考: 头部、文件表、压缩方法、角色名提取
~/bin/bg3-*.py            指向以上脚本的符号链接, 供终端直接调用
~/.config/systemd/user/bg3-honour-backup.service
                          守护单元, ExecStart 直接运行本目录的 bg3-honour-backup.py watch
~/.local/share/applications/bg3-honor-savior.desktop
                          应用菜单入口, 启动 savior.py
~/backups/bg3-honour/     快照数据: <存档名>/<时间戳>/ 与 <存档名>/_notes.json; 根目录另有 _labels.json(存档名→角色名, 通知用) 与 _replaced/ 回收站
```

TUI 与 GUI 用 importlib 按同目录加载核心(模块名 `bk`)与解包器(`bki`), 不复制核心逻辑。

每份快照目录里有 `_manifest.json`(逐文件 md5, 恢复前按它核对); 备份区根目录的附属物都以 `_` 开头, 枚举快照时一律排除: `_replaced/`(被替换下来的现场存档, 保留最近 20 次)、`_journal/`(恢复日志)、`_staging/`(恢复暂存)、`_restore.lock`(恢复锁)、`_labels.json`(存档名 → 角色名, 通知用).

## 测试

```bash
python3 -m unittest discover tests     # 核心(崩溃注入/并发/锁) + GUI(offscreen/线程压力), 约 10 秒
python3 smoke_test.py     # 真实渲染: 窗口短暂弹出, 读取真实备份数据, 抓图存 screenshot.png
```

offscreen 平台与 `QT_QPA_PLATFORMTHEME=kde` 的组合会段错误, 不要在 headless 下跑。

## Roadmap

- [ ] Windows 版决策(单 exe 需求出现时: Go+miqt 或 C++, 本 GUI 冻结为 UX 规格)
