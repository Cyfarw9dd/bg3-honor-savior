# BG3 荣誉救星 (bg3-honor-savior)

博德之门 3 荣誉模式存档备份: systemd 守护自动快照, GUI / TUI / CLI 三套前端共用同一份核心逻辑。核心只依赖 Python 标准库; 守护不依赖 GUI, GUI 关掉或崩掉不影响自动备份。面向 agent 的规则见 [AGENTS.md](AGENTS.md)。

## 运行

```bash
python3 savior.py                      # GUI(应用菜单里也有「BG3 荣誉救星」)
python3 bg3-honour-tui.py              # TUI
python3 bg3-honour-backup.py status    # CLI: status | backup | list | restore [N] [--save 存档名] [--dry-run] | prune | delete --id N | watch
```

依赖: Python 3.14+(标准库 `compression.zstd`); GUI 另需 PySide6; 系统通知需要 `notify-send`。守护状态: `systemctl --user status bg3-honour-backup`(GUI 状态栏也会显示)。
守护检测到存档消失(团灭删档)或自动快照失败时发系统通知(critical 级别, Plasma 下常驻直到点掉)。
CLI 与 TUI 已冻结, 不再维护; 它们与守护、GUI 共用的核心(`bg3-honour-backup.py`)仍在维护。

## GUI 功能

- 备份列表: 存档自带 WebP 截图缩略图 + 角色/地点/大小 + 状态列“当前存档”+ 粗体(md5 比对)
- 详情面板: 大截图 + 元信息 + 每备份备注(存 `_notes.json`, 不污染快照本体; 列表的备注列同步显示)
- 立即备份 / 恢复(游戏运行拦截 + `_replaced` 回收站 + md5 校验) / 移到回收站 / 刷新
- 立即备份与守护自动快照都会先比对存档内容: 与该存档最近一份备份相同就不新建行, 只把截图换成最新的
- 托盘常驻: 关窗收进托盘, 单击托盘图标恢复显示, 托盘菜单退出
- 状态栏常驻游戏/守护状态与备份占用; 操作成功的反馈走状态栏消息, 失败才弹框
- 工具栏右侧 ☰ 菜单(显示状态栏、关于); 记住窗口大小、分割条与状态栏显隐(`~/.config/bg3-honor-saviorrc`)
- 无存档或无备份时列表区显示占位页(立即备份 / 刷新), 无选中行时对应动作禁用
- 回到前台(从托盘点回、切回窗口)自动刷新, 显示期间每 15 秒刷新一次, 状态栏的游戏 / 守护状态跟着更新
- 相比 TUI 的修复: **存档被团灭删除后仍列出备份**, 可直接恢复重建(TUI 的缺口)

## 快捷键

F5 刷新 · Ctrl+B 立即备份 · Ctrl+R 恢复选中 · Del 移到回收站 · 双击列表项 = 恢复(Ctrl+B / Ctrl+R 为主, 单键 B / R 仍可用)

## 架构

```
bg3-honour-backup.py      核心: 快照 / 恢复 / 轮转 / watch 守护 + CLI(CLI、守护、TUI、GUI 共用的单一事实源)
bg3-save-inspect.py       .lsv 解包(LSPK v18 + LZ4/zstd), 格式见 docs/lsv-format.md
bg3-honour-tui.py         curses TUI
savior.py                 PySide6 GUI
smoke_test.py             GUI 冒烟测试
docs/lsv-format.md        .lsv 格式参考: 头部、文件表、压缩方法、角色名提取
~/bin/bg3-*.py            指向以上脚本的符号链接, 供终端直接调用
~/.config/systemd/user/bg3-honour-backup.service
                          守护单元, ExecStart 直接运行本目录的 bg3-honour-backup.py watch
~/.local/share/applications/bg3-honor-savior.desktop
                          应用菜单入口, 启动 savior.py
~/backups/bg3-honour/     快照数据: <存档名>/<时间戳>/, 外加 _notes.json 与 _replaced/ 回收站
```

TUI 与 GUI 用 importlib 按同目录加载核心(模块名 `bk`)与解包器(`bki`), 不复制核心逻辑。

## 测试

```bash
python3 smoke_test.py     # 真实渲染: 窗口短暂弹出, 读取真实备份数据, 抓图存 screenshot.png
```

offscreen 平台与 `QT_QPA_PLATFORMTHEME=kde` 的组合会段错误, 不要在 headless 下跑。

## Roadmap

- [ ] Windows 版决策(单 exe 需求出现时: Go+miqt 或 C++, 本 GUI 冻结为 UX 规格)
