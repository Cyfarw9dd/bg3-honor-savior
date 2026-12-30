# .lsv 存档格式(LSPK v18)

博德之门 3 的 `.lsv` 是一个 LSPK v18 包。本文记录 `bg3-save-inspect.py`(全量解包)和前端 `_peek`(只解 `meta.lsf` 与 `SaveInfo.json`)依赖的格式事实, 供改动解析代码时查阅。证据标注沿用知识库约定: **已证实** = 在本机真实存档上逐字节核对; **推断** = 由样本规律推出, 未对照 Larian 或 LSLib 实现; **未核查** = 代码有该分支但真实存档未覆盖。

样本: 2026-12-28 至 12-29 的 19 份荣誉模式快照(同一存档, 游戏版本 4.1.1.7854485, Steam/Proton)。文件表总长不变量与角色名提取在全部 19 份上核对; 全部条目的 flags 与数据块布局在其中 3 份上逐字节核对。

## 整体布局

```
0x00  头部, 40 字节
0x28  数据区: 各条目的压缩块, 顺序与文件表顺序无关
      文件表: [条目数 u32][LZ4 块长度 u32][LZ4 块 → 条目数 × 272 字节], 末尾即文件末尾
```

数据块之间以及最后一个数据块到文件表之间以 `0xad` 填充(样本中 0–63 字节); 样本中所有数据块与文件表的起始偏移都 ≡ 8 (mod 16)。已证实。读取只凭头部与文件表给出的偏移和长度, 不依赖对齐。

## 头部(40 字节)

| 偏移 | 类型 | 样本值 | 含义 | 证据 |
|---|---|---|---|---|
| 0x00 | char[4] | `LSPK` | 签名 | 已证实 |
| 0x04 | u32 | 18 | 包版本; 工具只接受 18 | 已证实 |
| 0x08 | u64 | — | 文件表偏移 | 已证实 |
| 0x10 | u32 | — | 文件表总长 = LZ4 块长度 + 8(含前两个 u32) | 已证实(19 份均相等) |
| 0x14 | u16 | 0 | 恒为 0; 推断为包标志 | 推断 |
| 0x16 | byte[16] | — | 随存档变化; 推断为文件表 MD5 | 推断 |
| 0x26 | u16 | 1 | 恒为 1; 推断为分卷数 | 推断 |

## 文件表

文件表偏移处先是两个小端 u32: 条目数 `num`、LZ4 块长度 `comp`(即头部文件表总长减 8); 紧跟 `comp` 字节的裸 LZ4 块(无帧头), 解压后恰为 `num × 272` 字节, 每条目 272 字节:

| 条目内偏移 | 类型 | 含义 |
|---|---|---|
| 0 | char[256] | 路径, ASCII, NUL 填充, 可含 `/`(如 `LevelCache/WLD_Main_A.lsf`) |
| 256 | u32 | 数据块偏移, 低 32 位 |
| 260 | u16 | 数据块偏移, 高 16 位; 样本中全为 0 |
| 262 | u8 | 分卷号; 样本中全为 0 |
| 263 | u8 | flags; 样本中全为 `0x23` |
| 264 | u32 | sizeOnDisk, 压缩块长度 |
| 268 | u32 | uncompressedSize, 解压后长度 |

`bg3-save-inspect.py` 以 `<IHBBII` 解析条目后 16 字节, 忽略偏移高 16 位与分卷号(单卷存档远小于 4 GiB)。

### flags 与压缩方法

`flags & 0x0F` 是压缩方法; 高 4 位工具忽略, 样本中恒为 `0x2`, 含义未核查。

| 值 | 方法 | 解码 | 证据 |
|---|---|---|---|
| 0x00 | 无压缩 | 原样 | 未核查 |
| 0x01 | zlib | `zlib.decompress` | 未核查 |
| 0x02 | LZ4 块 | `lz4_decode(blob, uncompressedSize)` | 未核查; 文件表本身是同款裸 LZ4 块, 解码器由此已证实 |
| 0x03 | zstd 帧 | `compression.zstd.ZstdFile` | 已证实(19 份的 `meta.lsf` 与 1 份的全部条目, 块首均为魔数 `28 b5 2f fd`) |

## 条目内容

荣誉模式存档固定 7 个条目(19 份一致):

| 路径 | 解压后大小 | 工具用途 |
|---|---|---|
| `meta.lsf` | 4.2 KB | 角色名(见下) |
| `StorySave.bin` | 38 MB | 不读取 |
| `Globals.lsf` | 3.0 MB | 不读取 |
| `HonourMode.WebP` | 142 KB | 存档截图; 快照目录里的同名文件直接作缩略图 |
| `SaveInfo.json` | 2.2 KB | 关卡等元信息 |
| `LevelCache/<关卡名>.lsf` | 13 MB | 不读取 |
| `LevelCache/SYS_CC_I.lsf` | 27 KB | 不读取 |

`_peek` 只解压 `meta.lsf` 与 `SaveInfo.json`, 其余条目跳过。

### SaveInfo.json

UTF-8 JSON, 顶层键: `Active Party`、`Current Level`、`Difficulty`、`Game Version`、`Platform`、`Save Name`。

- `Current Level`: 关卡内部名(样本 `WLD_Main_A`); 前端用 `LEVEL_ZH` 映射为中文, 未登记的显示内部名。
- `Difficulty`: 数组, 荣誉模式含 `RulesetHonour`。备份工具靠文件夹后缀 `__HonourMode` 识别, 这里是内容层面的旁证。
- `Active Party.Characters[]`: 每项含 `Origin`、`Race`、`Level`、`Position`、`Subregion`、`Classes[]`(`Main`、`Sub`)与经验值。自定义主角的 `Origin` 为 `Generic`, 不含角色名。

### meta.lsf 与角色名

LSF 二进制: 签名 `LSOF`, 格式版本 7, 引擎版本 700。工具不解析 LSF 结构, 只用 `cjk_strings` 在整段字节里找连续 CJK 字符(首字节 `0xE4–0xE9` 的 3 字节 UTF-8, 即 U+4E00–U+9FFF, 连续 2–12 个), `_peek` 取第一串作角色名。

已证实: 19 份的 `meta.lsf` 中角色名都是全文唯一的 CJK 串, 结束位置距文件末尾 46 字节, 紧前方有 2 字节二进制前缀。

提取不到的情形: 角色名不含 U+4E00–U+9FFF 的汉字(英文名、假名、谚文、扩展区汉字)时返回空串, 界面显示“—”; 单字名不匹配; 超过 12 字截到 12 字。


## LSF v7(`meta.lsf` / `profile8.lsf`)

`meta.lsf`(存档包内, 4.2 KB)与玩家档案 `profile8.lsf`(`PlayerProfiles/Public/`, 7 KB)都是 LSF v7 二进制. 只读解码器 `read_lsf` 按 LSLib 官方实现(`LSFReader.cs` / `LSFCommon.cs`)的布局写成, 并在本机两个文件上逐字节核对(2026-12-30)。已证实:

- 头 0x40 字节: `LSOF` | 版本 u32=7 | 引擎版本 i64(700) | 10 个 u32(字符串表/键表/节点表/属性表/值表各自的未压缩与磁盘大小) | 压缩标志 u8(低 4 位: 1 zlib, 2 LZ4, 3 zstd) | 3 字节 | 表格式 u32(1 = V3 邻接表, 0 = V2)。五段顺序: 字符串、键、节点、属性、值, 长度加起来正好等于文件大小。
- 字符串表: u32 桶数(本机 512), 每桶 u16 串数, 每串 u16 长度 + UTF-8; 名字按(桶号 >> 16 | 桶内序号)引用。
- V3 表(`profile8.lsf`): 节点 16 B `[名字, 父, 兄, 首属性]`, 属性 16 B `[名字, 类型+长度, 下一属性, 值偏移]`。V2 表(`meta.lsf`): 节点 12 B `[名字, 首属性, 父]`, 属性 12 B `[名字, 类型+长度, 节点号]`, 值偏移按出现顺序累加, 属性按节点号分组链接。无属性的节点首属性为 `0xFFFFFFFF`。
- 压缩: 字符串表/键表是裸 LZ4 块, 其余三段是 LZ4 帧(魔数 `04 22 4D 18`), 且 FLG 的 B.Indep=0 即**块间依赖**——整帧必须当一条连续流解码, 不能按块独立解。
- 属性类型号是 BG3 的实际编号, 不是 LSLib 教科书顺序: 22/23 = NUL 结尾定长字符串, 28 = `[u32 长度][UTF-8]`, 31 = UUID(16 B, 小端混合序, 与 `uuid.UUID(bytes_le=)` 一致), 32 = Int64, 19 = Bool(1 B), 6 = Float(4 B), 4 = Int32, 5 = UInt32, 2 = Short。

### 荣誉模式的标记(两处)

`meta.lsf` 根节点 `MetaData`(带属性的那个)里, 本机荣誉存档实测:

| 属性 | 值 | 含义 |
|---|---|---|
| `GameSessionID` | `b4375289-…` | 与存档文件夹名开头的 GUID 完全一致(同一 session) |
| `LeaderName` | `翠丝卡娅` | 主控角色名(任何文字都能取; 取代"第一串 CJK"的启发式) |
| `DisabledSingleSave` | `False` | 单存档约束是否已解除 |
| `DishonorDifficultySelection` | 零 GUID | 降级后选的难度; 零表示未降级 |
| `Difficulty` | `2` | 战术/荣誉档位 |

`profile8.lsf` 的 `DisabledSingleSaveSessions` 节点下, 每个子节点 `Object` 是一个 session GUID: 本机列表里是 `b0930231-…`(一局已结束的荣誉战役, 存档目录已不在), 当前局不在其中。

**推断**(与五个社区工具及论坛实测一致, 未在本机经历团灭): 团灭后选「以自定义模式继续」, 游戏把 `DisabledSingleSave` 置真、`DishonorDifficultySelection` 设成所选难度, 并把这局 GUID 追加进档案列表; "复活"即反向操作。恢复一份团灭前的快照会连带还原存档侧标记(整个 `.lsv` 被复制回去); 档案侧的那条 GUID 工具目前不处理。

`profile8.lsf` 在游戏每次存档时被重写(本机 mtime 比存档早 7 秒)。

## LZ4 块解码

`lz4_decode` 实现裸 LZ4 block 格式: 每个序列以 1 字节 token 开始, 高 4 位是字面量长度、低 4 位是匹配长度减 4, 任一为 15 时后接 255 填充的变长扩展; 字面量之后是 2 字节小端回溯偏移, 匹配可重叠复制; 末尾序列只有字面量。解压结果长度不等于 `uncompressedSize` 时抛 `ValueError`。
