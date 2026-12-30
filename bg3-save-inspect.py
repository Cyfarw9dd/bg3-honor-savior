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


def cjk_strings(data: bytes) -> list[str]:
    return [m.decode('utf-8') for m in
            re.findall(rb'(?:[\xe4-\xe9][\x80-\xbf][\x80-\xbf]){2,12}', data)]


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
    ap.add_argument('lsv', help='.lsv 存档文件路径')
    ap.add_argument('--extract', metavar='目录', help='把内部文件解到该目录')
    args = ap.parse_args()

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
