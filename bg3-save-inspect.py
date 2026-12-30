#!/usr/bin/env python3
"""BG3 存档(.lsv)查看器 — 解包 LSPK v18 并显示存档摘要
用法: bg3-save-inspect.py <存档.lsv> [--extract 目录]
零依赖: 纯 Python (LZ4 手写解码, zstd 用 3.14+ 标准库)
"""
import io
import json
import re
import struct
import sys
import tempfile
from compression import zstd
from pathlib import Path


def lz4_decode(src: bytes, out_size: int) -> bytes:
    dst = bytearray(); i = 0; n = len(src)
    while i < n:
        tok = src[i]; i += 1
        lit = tok >> 4
        if lit == 15:
            while i < n:
                b = src[i]; i += 1; lit += b
                if b != 255: break
        dst += src[i:i+lit]; i += lit
        if i >= n: break
        if i + 1 >= n:
            raise ValueError('LZ4 块截断: 缺回溯偏移')
        off = src[i] | (src[i+1] << 8); i += 2
        ml = tok & 0xF
        if ml == 15:
            while i < n:
                b = src[i]; i += 1; ml += b
                if b != 255: break
        ml += 4
        if len(dst) + ml > out_size:
            raise ValueError('LZ4 匹配长度超出目标大小')
        start = len(dst) - off
        if start < 0:
            raise ValueError('LZ4 回溯偏移超出已输出长度')
        for j in range(ml):
            dst.append(dst[start+j])
    if len(dst) != out_size:
        raise ValueError(f'LZ4 尺寸不符: {len(dst)} != {out_size}')
    return bytes(dst)


def read_package(lsv: Path) -> dict[str, bytes]:
    data = lsv.read_bytes()
    if data[:4] != b'LSPK':
        raise ValueError('不是 LSPK 包')
    version, = struct.unpack_from('<I', data, 4)
    if version != 18:
        raise ValueError(f'不支持的包版本 v{version} (仅测试过 v18)')
    flist_off, = struct.unpack_from('<Q', data, 8)
    num, comp = struct.unpack_from('<II', data, flist_off)
    toc = lz4_decode(data[flist_off+8:flist_off+8+comp], num*272)
    files = {}
    dec = zstd.ZstdDecompressor()
    for k in range(num):
        o = k*272
        name = toc[o:o+256].split(b'\x00')[0].decode('ascii', 'replace')
        off1, off2, part, flags, size_disk, uncomp = struct.unpack_from('<IHBBII', toc, o+256)
        blob = data[off1:off1+size_disk]
        method = flags & 0x0F
        if method == 0x02:   raw = lz4_decode(blob, uncomp)
        elif method == 0x03:
            with zstd.ZstdFile(io.BytesIO(blob)) as f:
                raw = f.read()
        elif method == 0x01:
            import zlib; raw = zlib.decompress(blob)
        elif method == 0x00: raw = blob
        else: raise ValueError(f'未知压缩方法 0x{method:02x} ({name})')
        files[name] = raw
    return files



def peek_entries(data, wanted):
    """只解出 LSPK 包里指定的几个条目(如 {'meta.lsf', 'SaveInfo.json'}), 其余不解; 返回 {名字: 字节}.
    守护与 GUI 用它避免解压 38 MB 的 StorySave.bin"""
    if data[:4] != b'LSPK':
        raise ValueError('不是 LSPK 包')
    flist_off, = struct.unpack_from('<Q', data, 8)
    num, comp = struct.unpack_from('<II', data, flist_off)
    toc = lz4_decode(data[flist_off+8:flist_off+8+comp], num*272)
    out = {}
    for k in range(num):
        o = k*272
        name = toc[o:o+256].split(b'\x00')[0].decode('ascii', 'replace')
        if name not in wanted:
            continue
        off1, off2, part, flags, size_disk, uncomp = struct.unpack_from('<IHBBII', toc, o+256)
        blob = data[off1:off1+size_disk]
        method = flags & 0x0F
        if method == 0x02:
            out[name] = lz4_decode(blob, uncomp)
        elif method == 0x03:
            with zstd.ZstdFile(io.BytesIO(blob)) as f:
                out[name] = f.read()
        elif method == 0x01:
            import zlib
            out[name] = zlib.decompress(blob)
        elif method == 0x00:
            out[name] = blob
        else:
            raise ValueError(f'未知压缩方法 0x{method:02x} ({name})')
    return out


def cjk_strings(data: bytes) -> list[str]:
    return [m.decode('utf-8') for m in
            re.findall(rb'(?:[\xe4-\xe9][\x80-\xbf][\x80-\xbf]){2,12}', data)]



# ---------- LSF(Larian 序列化格式) v7 只读解码 ----------
# 布局依据 LSLib 官方实现(LSFReader.cs / LSFCommon.cs), 并在本机 BG3 4.1.1.7854485 的
# meta.lsf(V2 表) 与 profile8.lsf(V3 表) 上逐字节核对. 只读, 不写.
# 头 0x40 字节: "LSOF" | 版本 u32=7 | 引擎版本 i64 | 10 个 u32(字符串/键/节点/属性/值 各自的
# 未压缩与磁盘大小) | 压缩标志 u8(低 4 位: 1 zlib 2 LZ4 3 zstd) | 3 字节 | 表格式 u32(1=V3 邻接表, 0=V2)
# 字符串表: u32 桶数, 每桶 u16 串数, 每串 u16 长度 + UTF-8. 名字按 (桶号, 桶内序号) 引用.
# V3: 节点 16 B[名字, 父, 兄, 首属性], 属性 16 B[名字, 类型+长度, 下一属性, 值偏移]
# V2: 节点 12 B[名字, 首属性, 父], 属性 12 B[名字, 类型+长度, 节点号], 值偏移按出现顺序累加
# LZ4 段: 字符串表/键表是裸块, 其余是 LZ4 帧且块间依赖(整帧当一条流解).

import uuid

_LSF_FRAME_MAGIC = 0x184D2204


def lz4_decode_into(src, dst):
    """裸 LZ4 块追加解码到 dst(ByteArray); 匹配可回溯到 dst 里更早的数据(依赖块要用)"""
    i, n = 0, len(src)
    while i < n:
        tok = src[i]; i += 1
        lit = tok >> 4
        if lit == 15:
            while i < n:
                b = src[i]; i += 1; lit += b
                if b != 255: break
        dst += src[i:i+lit]; i += lit
        if i >= n: break
        if i + 1 >= n:
            raise ValueError('LZ4 块截断: 缺回溯偏移')
        off = src[i] | (src[i+1] << 8); i += 2
        ml = tok & 0xF
        if ml == 15:
            while i < n:
                b = src[i]; i += 1; ml += b
                if b != 255: break
        ml += 4
        if len(dst) + ml > 1 << 62:
            raise ValueError('LZ4 匹配长度超出目标大小')
        start = len(dst) - off
        if start < 0:
            raise ValueError('LZ4 回溯偏移超出已输出长度')
        for _ in range(ml):
            dst.append(dst[start]); start += 1
    return dst


def _lz4_frame(data, expected):
    """LZ4 帧: 帧头(FLG/BD/[内容长度 u64]/校验字节) → [块长 u32][块]* → 0 结束; 块间依赖, 支持未压缩块"""
    flg, o = data[4], 6
    if flg & 0x08: o += 8
    o += 1
    out = bytearray()
    while True:
        n = struct.unpack_from('<I', data, o)[0]; o += 4
        if n == 0: break
        if n & 0x80000000:
            out += data[o:o + (n & 0x7fffffff)]; o += n & 0x7fffffff
        else:
            lz4_decode_into(data[o:o + n], out); o += n
    if expected and len(out) != expected:
        raise ValueError(f'LZ4 帧长度不符: {len(out)} != {expected}')
    return bytes(out), o


def _lsf_section(data, pos, unc, disk, method):
    if disk == 0 and unc == 0:
        return b'', pos
    if disk == 0:
        return data[pos:pos + unc], pos + unc
    blob = data[pos:pos + disk]
    if method == 2:
        if struct.unpack_from('<I', blob, 0)[0] == _LSF_FRAME_MAGIC:
            out, rel = _lz4_frame(blob, unc)
            return out, pos + rel
        return lz4_decode(blob, unc), pos + disk
    if method == 1:
        import zlib
        return zlib.decompress(blob), pos + disk
    if method == 3:
        from compression import zstd
        with zstd.ZstdFile(io.BytesIO(blob)) as f:
            return f.read(), pos + disk
    raise ValueError(f'不支持的 LSF 压缩方法 {method}')


def _lsf_value(type_id, raw):
    """按属性类型解码. 类型号是 BG3 LSF v7 的实际编号(本机样本核对), 不是 LSLib 教科书顺序"""
    n = len(raw)
    if type_id in (22, 23):                 # NUL 结尾定长字符串
        return raw.split(b'\x00', 1)[0].decode('utf-8', 'replace')
    if n == 1:
        return (raw[0] != 0) if type_id == 19 else raw[0]   # 19 = Bool
    if n == 2:
        return struct.unpack('<h', raw)[0]
    if n == 4:
        return struct.unpack('<f', raw)[0] if type_id == 6 else struct.unpack('<i', raw)[0]
    if n == 8:
        return struct.unpack('<q', raw)[0]
    if n == 16 and type_id == 31:           # UUID
        return str(uuid.UUID(bytes_le=raw))
    if type_id == 28:                       # [u32 长度][UTF-8]
        ln = struct.unpack_from('<I', raw, 0)[0]
        if 4 + ln <= n:
            return raw[4:4 + ln].decode('utf-8', 'replace')
    return raw.hex()


def read_lsf(data):
    """LSF v7 → 节点列表 [{name, parent, attrs, index}](按文件顺序). 其它版本抛 ValueError"""
    if data[:4] != b'LSOF':
        raise ValueError('不是 LSF(签名不是 LSOF)')
    version, = struct.unpack_from('<I', data, 4)
    if version != 7:
        raise ValueError(f'不支持的 LSF 版本 v{version}(只测试过 v7)')
    sizes = struct.unpack_from('<10I', data, 0x10)
    method = data[0x38] & 0x0F
    fmt, = struct.unpack_from('<I', data, 0x3c)
    pos = 0x40
    strs, pos = _lsf_section(data, pos, sizes[0], sizes[1], method)
    keys, pos = _lsf_section(data, pos, sizes[2], sizes[3], method)
    nodes, pos = _lsf_section(data, pos, sizes[4], sizes[5], method)
    attrs, pos = _lsf_section(data, pos, sizes[6], sizes[7], method)
    vals, pos = _lsf_section(data, pos, sizes[8], sizes[9], method)
    if pos != len(data):
        raise ValueError(f'段长与文件不符: {pos} != {len(data)}')
    buckets, o = [], 4
    for _ in range(struct.unpack_from('<I', strs, 0)[0]):
        cnt, = struct.unpack_from('<H', strs, o); o += 2
        bucket = []
        for _ in range(cnt):
            ln, = struct.unpack_from('<H', strs, o); o += 2
            bucket.append(strs[o:o + ln].decode('utf-8', 'replace')); o += ln
        buckets.append(bucket)
    name = lambda ref: buckets[ref >> 16][ref & 0xffff]
    first_of, chains = {}, {}
    if fmt == 1:
        entries_n = [struct.unpack_from('<Iiii', nodes, i * 16) for i in range(len(nodes) // 16)]
        entries_a = [struct.unpack_from('<IIiI', attrs, i * 16) for i in range(len(attrs) // 16)]
    else:
        entries_n = [(nh, first, parent) for nh, first, parent in
                     (struct.unpack_from('<IIi', nodes, i * 12) for i in range(len(nodes) // 12))]
        entries_a, off = [], 0
        for i in range(len(attrs) // 12):
            nh, tl, node = struct.unpack_from('<III', attrs, i * 12)
            entries_a.append((nh, tl, -1, off)); off += tl >> 6
            chains.setdefault(node, []).append(i)
        for node, idxs in chains.items():
            for a, b in zip(idxs, idxs[1:]):
                nh, tl, _, o_ = entries_a[a]; entries_a[a] = (nh, tl, b, o_)
            first_of[node] = idxs[0]
        entries_n = [(nh, parent, -1, first_of.get(i, -1) if first >= 0xFFFFFFFF else first)
                     for i, (nh, first, parent) in enumerate(entries_n)]
    out = []
    for index, (nh, parent, _, first) in enumerate(entries_n):
        attrs_d, a = {}, first
        while 0 <= a < len(entries_a):
            an, tl, nxt, off = entries_a[a]
            attrs_d.setdefault(name(an), _lsf_value(tl & 0x3f, vals[off:off + (tl >> 6)]))
            a = nxt
        out.append({'name': name(nh), 'parent': parent, 'attrs': attrs_d, 'index': index})
    for i in range(len(keys) // 8):
        ni, kn = struct.unpack_from('<II', keys, i * 8)
        if ni < len(out):
            out[ni]['key'] = name(kn)
    return out


def lsf_find(nodes, name):
    """第一个叫 name 且带属性的节点 → 属性字典; 没有返回 {}"""
    for n in nodes:
        if n['name'] == name and n['attrs']:
            return n['attrs']
    return {}


def lsf_children(nodes, name):
    """叫 name 的节点(取第一个)的子节点列表"""
    parent = next((n for n in nodes if n['name'] == name), None)
    if parent is None:
        return []
    return [n for n in nodes if n['parent'] == parent['index']]


def save_honour_state(meta_lsf):
    """从 meta.lsf 读荣誉模式相关状态. 返回 dict:
    leader(主控名, LeaderName 属性), session(GameSessionID), single_save_disabled(DisabledSingleSave),
    dishonor(DishonorDifficultySelection, 零 GUID 表示未降级), difficulty"""
    md = lsf_find(read_lsf(meta_lsf), 'MetaData')
    if not md:
        raise ValueError('meta.lsf 里没有带属性的 MetaData 节点')
    return {'leader': md.get('LeaderName'), 'session': md.get('GameSessionID'),
            'single_save_disabled': bool(md.get('DisabledSingleSave')),
            'dishonor': md.get('DishonorDifficultySelection'), 'difficulty': md.get('Difficulty')}


def profile_disabled_sessions(profile_lsf):
    """profile8.lsf 的 DisabledSingleSaveSessions 列表(已关闭荣誉模式的 session GUID, 小写)"""
    nodes = read_lsf(profile_lsf)
    return [str(c['attrs'].get('Object', '')).lower() for c in lsf_children(nodes, 'DisabledSingleSaveSessions')]


def lsf_dump(nodes, out):
    """把节点树按缩进打印到 out(调试用)"""
    depth = {}
    for n in nodes:
        p = n['parent']
        depth[n['index']] = 0 if p < 0 else depth.get(p, 0) + 1
        attrs = '; '.join(f'{k}={v!r}' for k, v in n['attrs'].items())
        out.write('  ' * depth[n['index']] + n['name'] + (': ' + attrs if attrs else '') + '\n')


def verify_lsv(path) -> str | None:
    """结构校验: 头部与文件表的偏移/长度自洽, 文件表能解出 num×272 字节, 每个条目的数据块落在文件内且
    在文件表之前, 不带分卷/高偏移, 压缩方法已知. 只读文件表不解压大数据块, 适合每次快照都调用.
    返回 None 表示通过, 否则返回原因; 任何内部异常都转成原因, 不往外抛"""
    try:
        return _verify_lsv(path)
    except Exception as e:
        return f'校验器异常: {e!r}'


def _verify_lsv(path) -> str | None:
    try:
        data = path.read_bytes()
    except OSError as e:
        return f'无法读取: {e}'
    if len(data) < 40:
        return f'文件过短: {len(data)} 字节'
    if data[:4] != b'LSPK':
        return '签名不是 LSPK'
    version, = struct.unpack_from('<I', data, 4)
    if version != 18:
        return f'包版本 v{version} (只认 v18)'
    flist_off, flist_total = struct.unpack_from('<QI', data, 8)
    if flist_off < 40 or flist_off + 8 > len(data):
        return '文件表偏移不合法'
    num, comp = struct.unpack_from('<II', data, flist_off)
    if flist_off + 8 + comp != len(data) or flist_total != comp + 8:
        return '文件表长度与头部/文件大小不自洽'
    if num == 0 or num > 4096:
        return f'条目数异常: {num}'
    try:
        toc = lz4_decode(data[flist_off+8:flist_off+8+comp], num*272)
    except (ValueError, IndexError, struct.error) as e:
        return f'文件表解压失败: {e!r}'
    for k in range(num):
        off1, off2, part, flags, size_disk, uncomp = struct.unpack_from('<IHBBII', toc, k*272 + 256)
        name = toc[k*272:k*272+256].split(b'\x00')[0].decode('ascii', 'replace')
        if part != 0 or off2 != 0:
            return f'条目 {name} 带分卷/高偏移, 工具不支持'
        if off1 < 40 or off1 + size_disk > flist_off:
            return f'条目 {name} 的数据块位置不合法'
        if flags & 0x0F > 0x03:
            return f'条目 {name} 使用未知压缩方法 0x{flags & 0x0F:02x}'
    return None


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument('lsv', help='.lsv 存档文件路径, 或 --lsf 模式下的 .lsf 文件')
    ap.add_argument('--lsf', action='store_true', help='把参数当作 .lsf 文件解成树打印(调试用)')
    ap.add_argument('--honour', action='store_true', help='只打印存档内的荣誉模式状态')
    ap.add_argument('--extract', metavar='目录', help='把内部文件解到该目录')
    args = ap.parse_args()

    if args.lsf:
        lsf_dump(read_lsf(Path(args.lsv).read_bytes()), sys.stdout)
        return
    if args.honour:
        import json as _json
        state = save_honour_state(read_package(Path(args.lsv))['meta.lsf'])
        state['difficulty'] = state['difficulty']
        print(_json.dumps(state, ensure_ascii=False, indent=1))
        return
    files = read_package(Path(args.lsv))
    print(f'{args.lsv} — {len(files)} 个内部文件:')
    for name, raw in files.items():
        print(f'  {name:40s} {len(raw):>10} 字节')

    if 'SaveInfo.json' in files:
        info = json.loads(files['SaveInfo.json'])
        party = info.get('Active Party', {}).get('Characters', [])
        print(f"\n规则集: {', '.join(info.get('Difficulty', []))}")
        print(f'存档名: {info.get('Save Name')}  版本: {info.get('Game Version')}')
        print(f'地图: {info.get('Current Level')}')
        print('队伍:')
        for c in party:
            cls = c.get('Classes', [{}])[0]
            sub = cls.get('Sub', '')
            print(f"  - {c.get('Origin')}  {c.get('Race')}  "
                  f"Lv{c.get('Level')} {cls.get('Main')}"
                  f"{'('+sub+')' if sub else ''}")

    meta = files.get('meta.lsf', b'')
    names = cjk_strings(meta)
    if names:
        print(f"\nmeta.lsf 中的中文名(角色名): {'、'.join(names)}")

    if args.extract:
        out = Path(args.extract); out.mkdir(parents=True, exist_ok=True)
        for name, raw in files.items():
            if name.startswith('/') or '..' in Path(name).parts:
                print(f'跳过可疑路径: {name}')
                continue
            p = out/name; p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(raw)
        print(f'\n已解包到 {out}')


if __name__ == '__main__':
    main()
