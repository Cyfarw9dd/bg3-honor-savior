# .lsv save format (LSPK v18)

A Baldur's Gate 3 `.lsv` file is an LSPK v18 package. This document records the format facts that `bg3-save-inspect.py` (full unpack) and the front ends' `_peek` (which only extracts `meta.lsf` and `SaveInfo.json`) depend on, for whoever changes the parsing code. Evidence labels follow the knowledge-base convention: **Verified** = checked byte for byte against real saves on this machine; **Inferred** = derived from sample patterns without consulting Larian's or LSLib's implementation; **Unchecked** = the code has the branch but no real save exercised it.

Samples: 19 Honour Mode snapshots taken 2026-12-28 to 12-29 (one save, game version 4.1.1.7854485, Steam/Proton). The file-table length invariant and the character-name extraction were checked on all 19; the flags and data-block layout of every entry were checked byte for byte on 3 of them.

## Overall layout

```
0x00  header, 40 bytes
0x28  data area: compressed blocks of the entries, in any order relative to the file table
      file table: [entry count u32][LZ4 block length u32][LZ4 block → entry count × 272 bytes], ending at end of file
```

Data blocks, and the gap between the last data block and the file table, are padded with `0xad` (0–63 bytes in the samples); in the samples every data block and the file table start at an offset ≡ 8 (mod 16). Verified. Reading relies only on the offsets and lengths given by the header and the file table, never on alignment.

## Header (40 bytes)

| Offset | Type | Sample | Meaning | Evidence |
|---|---|---|---|---|
| 0x00 | char[4] | `LSPK` | signature | Verified |
| 0x04 | u32 | 18 | package version; the tool accepts only 18 | Verified |
| 0x08 | u64 | — | file-table offset | Verified |
| 0x10 | u32 | — | total file-table length = LZ4 block length + 8 (the two leading u32) | Verified (equal on all 19) |
| 0x14 | u16 | 0 | always 0; inferred package flags | Inferred |
| 0x16 | byte[16] | — | changes with the save; inferred file-table MD5 | Inferred |
| 0x26 | u16 | 1 | always 1; inferred number of volumes | Inferred |

## File table

At the file-table offset come two little-endian u32 — the entry count `num` and the LZ4 block length `comp` (the header's total file-table length minus 8) — followed by `comp` bytes of a raw LZ4 block (no frame header) that decompresses to exactly `num × 272` bytes, 272 per entry:

| Offset in entry | Type | Meaning |
|---|---|---|
| 0 | char[256] | path, ASCII, NUL padded, may contain `/` (e.g. `LevelCache/WLD_Main_A.lsf`) |
| 256 | u32 | data-block offset, low 32 bits |
| 260 | u16 | data-block offset, high 16 bits; 0 in all samples |
| 262 | u8 | volume number; 0 in all samples |
| 263 | u8 | flags; `0x23` in all samples |
| 264 | u32 | sizeOnDisk, compressed block length |
| 268 | u32 | uncompressedSize |

`bg3-save-inspect.py` parses the last 16 bytes of an entry as `<IHBBII` and ignores the high 16 offset bits and the volume number (a single-volume save is far below 4 GiB).

### flags and compression methods

`flags & 0x0F` is the compression method; the tool ignores the high 4 bits, which were always `0x2` in the samples (meaning unchecked).

| Value | Method | Decoding | Evidence |
|---|---|---|---|
| 0x00 | none | as is | Unchecked |
| 0x01 | zlib | `zlib.decompress` | Unchecked |
| 0x02 | LZ4 block | `lz4_decode(blob, uncompressedSize)` | Unchecked for entries; the file table itself is the same kind of raw LZ4 block, so the decoder is verified through it |
| 0x03 | zstd frame | `compression.zstd.ZstdFile` | Verified (the `meta.lsf` of all 19 and every entry of 1; block starts with the magic `28 b5 2f fd`) |

## Entry contents

An Honour Mode save always has 7 entries (consistent across all 19):

| Path | Uncompressed size | Used by the tool |
|---|---|---|
| `meta.lsf` | 4.2 KB | party leader, Honour Mode flags (see below) |
| `StorySave.bin` | 38 MB | not read |
| `Globals.lsf` | 3.0 MB | not read |
| `HonourMode.WebP` | 142 KB | the save's screenshot; the file of the same name in a snapshot directory is the thumbnail |
| `SaveInfo.json` | 2.2 KB | level and other metadata |
| `LevelCache/<level>.lsf` | 13 MB | not read |
| `LevelCache/SYS_CC_I.lsf` | 27 KB | not read |

`_peek` extracts only `meta.lsf` and `SaveInfo.json`; the other entries are skipped.

### SaveInfo.json

UTF-8 JSON with top-level keys `Active Party`, `Current Level`, `Difficulty`, `Game Version`, `Platform`, `Save Name`.

- `Current Level`: the level's internal name (`WLD_Main_A` in the sample); the front ends map it to Chinese through `LEVEL_ZH` and show the internal name when it is not registered.
- `Difficulty`: an array that contains `RulesetHonour` for Honour Mode. The backup tool recognises Honour saves by the folder suffix `__HonourMode`; this is corroboration at the content level.
- `Active Party.Characters[]`: each has `Origin`, `Race`, `Level`, `Position`, `Subregion`, `Classes[]` (`Main`, `Sub`) and experience. A custom player character has `Origin` `Generic` and carries no name here.

### meta.lsf and the party leader's name

`meta.lsf` is an LSF binary (signature `LSOF`, format version 7, engine version 700); its layout is described in the next section. The party leader's name is the `LeaderName` attribute of the root `MetaData` node and is read through the LSF decoder, so any script works.

Legacy heuristic, kept only as a fallback: `cjk_strings` scans the whole of `meta.lsf` for runs of CJK characters (3-byte UTF-8 starting `0xE4–0xE9`, i.e. U+4E00–U+9FFF, 2–12 in a row) and the first run is taken as the name. Verified: in all 19 samples that run is the only CJK string in the file, ends 46 bytes before the end of the file and is preceded by a 2-byte binary prefix. It fails for names without U+4E00–U+9FFF characters (Latin, kana, hangul, extension blocks), for single-character names, and truncates at 12 characters.

## LSF v7 (`meta.lsf` / `profile8.lsf`)

`meta.lsf` (inside the save package, 4.2 KB) and the player profile `profile8.lsf` (`PlayerProfiles/Public/`, 7 KB) are both LSF v7 binaries. The read-only decoder `read_lsf` follows the layout of LSLib's implementation (`LSFReader.cs` / `LSFCommon.cs`) and was checked byte for byte against both files on this machine (2026-12-30). Verified:

- 0x40-byte header: `LSOF` | version u32 = 7 | engine version i64 (700) | ten u32 (uncompressed and on-disk sizes of the string, key, node, attribute and value tables) | compression flags u8 (low 4 bits: 1 zlib, 2 LZ4, 3 zstd) | 3 bytes | table format u32 (1 = V3 adjacency tables, 0 = V2). The five sections follow in the order strings, keys, nodes, attributes, values, and their lengths add up to exactly the file size.
- String table: u32 bucket count (512 on this machine), then per bucket a u16 string count and per string a u16 length + UTF-8. Names are referenced as (bucket index << 16 | index within bucket).
- V3 tables (`profile8.lsf`): nodes 16 B `[name, parent, sibling, first attribute]`, attributes 16 B `[name, type+length, next attribute, value offset]`. V2 tables (`meta.lsf`): nodes 12 B `[name, first attribute, parent]`, attributes 12 B `[name, type+length, node index]`, with value offsets accumulated in order of appearance and attributes chained per node. A node without attributes has first attribute `0xFFFFFFFF`.
- Compression: the string and key tables are raw LZ4 blocks; the other three sections are LZ4 frames (magic `04 22 4D 18`) whose FLG has B.Indep = 0, i.e. **blocks depend on each other** — the whole frame must be decoded as one continuous stream, never block by block.
- Attribute type ids are BG3's actual numbering, not LSLib's textbook order: 22/23 = NUL-terminated fixed strings, 28 = `[u32 length][UTF-8]`, 31 = UUID (16 B, mixed-endian, same as `uuid.UUID(bytes_le=)`), 32 = Int64, 19 = Bool (1 B), 6 = Float (4 B), 4 = Int32, 5 = UInt32, 2 = Short.

### The Honour Mode flags (two places)

In the root `MetaData` node (the one with attributes) of `meta.lsf`, measured on this machine's Honour save:

| Attribute | Value | Meaning |
|---|---|---|
| `GameSessionID` | `b4375289-…` | identical to the GUID at the start of the save folder name (same session) |
| `LeaderName` | `翠丝卡娅` | the party leader's name (any script; replaces the first-CJK-string heuristic) |
| `DisabledSingleSave` | `False` | whether the single-save constraint has been lifted |
| `DishonorDifficultySelection` | zero GUID | the difficulty chosen after demotion; zero means not demoted |
| `Difficulty` | `2` | Tactician/Honour tier |

Under the `DisabledSingleSaveSessions` node of `profile8.lsf`, each child node's `Object` is a session GUID. On this machine the list holds `b0930231-…` (an earlier Honour run that has ended; its save folder is gone) and the current run is not in it.

**Inferred** (consistent with five community tools and forum reports; no wipe has happened on this machine): after a wipe, choosing "continue in Custom Mode" sets `DisabledSingleSave` to true, sets `DishonorDifficultySelection` to the chosen difficulty and appends the run's GUID to the profile list; "reviving" is the reverse. Restoring a pre-wipe snapshot restores the in-save flag along with it (the whole `.lsv` is copied back); the GUID on the profile side is currently not handled by the tool.

`profile8.lsf` is rewritten every time the game saves (on this machine its mtime is 7 s earlier than the save).

## LZ4 block decoding

`lz4_decode` implements the raw LZ4 block format: each sequence starts with a 1-byte token whose high 4 bits are the literal length and whose low 4 bits are the match length minus 4; either being 15 is followed by a variable-length extension of 255-filled bytes; after the literals comes a 2-byte little-endian back-reference offset and matches may overlap; the final sequence has literals only. A result whose length differs from `uncompressedSize` raises `ValueError`.
