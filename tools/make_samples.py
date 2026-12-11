#!/usr/bin/env python3
"""本地生成样包与坏包样本（全部本地生成）。

正常混合包 samples/sample_mixed_96MiB.zip：
- 展开后精确 96 MiB（100,663,296 字节），共 12 页；
- 页名按 GBK 编码且不置 UTF-8 标志（旧光盘风格），本地头直接带 CRC 与尺寸；
- 含可压的 Stored 页（转换后应转为更小的 Deflate）、若干 Deflate 页、
  第 6、7 页同名的「重名页」，以及一页 **32 MiB 不可压 Stored 页**；
- 转换后总大小应 ≤ 36 MiB（主要是那页 32 MiB 不可压数据）。

末页损坏副本 samples/sample_mixed_96MiB_corrupt.zip：首张 Stored 页翻 1 字节，
CRC 不符。

坏包样本 samples/bad/：
  bad_magic.zip            本地头魔数损坏
  bad_magic_cd.zip         中心目录包头魔数损坏
  truncated.zip            文件被截断（缺 EOCD）
  truncated_data.zip       条目数据区越过中心目录（数据被截）
  bad_crc_stored.zip       Stored 页内容翻转，CRC 不符
  bad_crc_deflate.zip      Deflate 页内容损坏
  bad_local_vs_cd.zip      本地头 CRC 与中心目录不符
  overlap_entries.zip      两个条目共用同一段数据区（区间重叠）
  deflate_oversize.zip     Deflate 解压长度超过声明
  deflate_trailing.zip     Deflate 流结束后带尾字节

全程分块生成，脚本自身内存与页大小无关。
"""

from __future__ import annotations

import os
import random
import struct
import sys
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SAMPLE_DIR = os.path.join(ROOT, "samples")
BAD_DIR = os.path.join(SAMPLE_DIR, "bad")
MIXED_PATH = os.path.join(SAMPLE_DIR, "sample_mixed_96MiB.zip")
CORRUPT_PATH = os.path.join(SAMPLE_DIR, "sample_mixed_96MiB_corrupt.zip")

MiB = 1024 * 1024
CHUNK = 64 * 1024

LOCAL_SIG = b"PK\x03\x04"
CD_SIG = b"PK\x01\x02"
EOCD_SIG = b"PK\x05\x06"

# (页名, 方法 0=Stored/8=Deflate, 内容类型, 大小)
PAGE_SPECS = [
    ("档案-001-封面.txt", 0, "text", 8 * MiB),
    ("档案-002-目录.txt", 8, "text", 8 * MiB),
    ("档案-003-正文.txt", 0, "text", 4 * MiB),
    ("档案-004-附图.txt", 8, "text", 4 * MiB),
    ("档案-005-附录.txt", 0, "text", 4 * MiB),
    ("重名页.txt", 8, "text", 4 * MiB),          # 同名页 A
    ("重名页.txt", 0, "text", 4 * MiB),          # 同名页 B
    ("档案-008-索引.txt", 8, "text", 4 * MiB),
    ("档案-009-勘误.txt", 0, "text", 4 * MiB),
    ("档案-010-封底.txt", 8, "text", 12 * MiB),
    ("不可压-32MiB.bin", 0, "random", 32 * MiB),
    ("末页-小.txt", 0, "text", 8 * MiB),
]
assert sum(s[3] for s in PAGE_SPECS) == 96 * MiB


def _text_page(page_index: int, size: int):
    """可压缩内容：确定性周期文本，Deflate 可压到极小。"""
    seed_line = f"ARCHIVE PAGE {page_index:02d} | 档案页 {page_index:02d} | ".encode("utf-8")
    pattern = (seed_line + b"0123456789 " * 8 + b"\n") * 8
    done = 0
    block_no = 0
    while done < size:
        n = min(CHUNK, size - done)
        block = (pattern * (n // len(pattern) + 1))[:n]
        # 每块插入少量计数，避免完全相同但保持可压
        if n >= 16:
            block = block[:-16] + (b"%016d" % block_no)
        done += n
        block_no += 1
        yield block


def _random_page(page_index: int, size: int):
    """不可压缩内容：确定性伪随机字节。"""
    rng = random.Random(0x5EED + page_index)
    done = 0
    while done < size:
        n = min(CHUNK, size - done)
        done += n
        yield rng.randbytes(n)


def _iter_page(page_index: int, kind: str, size: int):
    return _text_page(page_index, size) if kind == "text" else _random_page(page_index, size)


def build_zip(path: str) -> None:
    central = []
    with open(path, "wb") as z:
        for idx, (name, method, kind, size) in enumerate(PAGE_SPECS):
            name_bytes = name.encode("gbk")
            crc = 0
            local_offset = z.tell()
            hdr_pos = z.tell()
            # 先占位本地头，写完数据后回填 CRC / 尺寸
            z.write(struct.pack(
                "<4sHHHHHIIIHH", LOCAL_SIG, 20, 0, method, 0, 0x21,
                0, 0, 0, len(name_bytes), 0,
            ))
            z.write(name_bytes)
            if method == 0:
                for chunk in _iter_page(idx, kind, size):
                    crc = zlib.crc32(chunk, crc)
                    z.write(chunk)
                comp_size = size
            else:
                compressor = zlib.compressobj(6, zlib.DEFLATED, -15)
                comp_size = 0
                for chunk in _iter_page(idx, kind, size):
                    crc = zlib.crc32(chunk, crc)
                    blob = compressor.compress(chunk)
                    if blob:
                        comp_size += len(blob)
                        z.write(blob)
                blob = compressor.flush()
                comp_size += len(blob)
                z.write(blob)
            here = z.tell()
            z.seek(hdr_pos + 14)
            z.write(struct.pack("<III", crc, comp_size, size))
            z.seek(here)
            central.append((name_bytes, method, crc, comp_size, size, local_offset))

        cd_offset = z.tell()
        for name_bytes, method, crc, comp_size, size, local_offset in central:
            z.write(struct.pack(
                "<4sHHHHHHIIIHHHHHII", CD_SIG, 0x0314, 20, 0, method, 0, 0x21,
                crc, comp_size, size, len(name_bytes), 0, 0, 0, 0, 0, local_offset,
            ))
            z.write(name_bytes)
        cd_size = z.tell() - cd_offset
        z.write(struct.pack(
            "<4sHHHHIIH", EOCD_SIG, 0, 0, len(central), len(central),
            cd_size, cd_offset, 0,
        ))
        z.flush()
        os.fsync(z.fileno())


def make_corrupt_copy(src: str, dst: str) -> int:
    """复制正常包，并把第一张 Stored 页的首字节翻转。返回被翻转的偏移。"""
    with open(src, "rb") as f:
        blob = f.read()
    # 第一个本地头位于偏移 0，其数据区在包头 + 页名之后
    name_len = struct.unpack("<H", blob[26:28])[0]
    extra_len = struct.unpack("<H", blob[28:30])[0]
    data_abs = 30 + name_len + extra_len
    with open(dst, "wb") as f:
        f.write(blob)
    with open(dst, "r+b") as f:
        f.seek(data_abs)
        first = f.read(1)
        f.seek(data_abs)
        f.write(bytes([first[0] ^ 0xFF]))
        f.flush()
        os.fsync(f.fileno())
    return data_abs


# ---------------------------------------------------------------- 坏包生成

def _deflate(data: bytes) -> bytes:
    c = zlib.compressobj(6, zlib.DEFLATED, -15)
    return c.compress(data) + c.flush()


def _small_zip(entries) -> bytes:
    """entries: [(name, method, payload)]；payload 为 Stored 原始内容或 Deflate 原始流。"""
    out = bytearray()
    central = []
    for name, method, payload, uncomp in entries:
        blob = payload
        crc = zlib.crc32(payload) & 0xFFFFFFFF if method == 0 else zlib.crc32(uncomp[1]) & 0xFFFFFFFF
        uncomp_size = len(payload) if method == 0 else uncomp[0]
        local = len(out)
        out += struct.pack("<4sHHHHHIIIHH", LOCAL_SIG, 20, 0, method, 0, 0x21,
                           crc, len(blob), uncomp_size, len(name), 0)
        out += name + blob
        central.append((name, method, crc, len(blob), uncomp_size, local))
    cd = len(out)
    for name, method, crc, cs, us, local in central:
        out += struct.pack("<4sHHHHHHIIIHHHHHII", CD_SIG, 0x0314, 20, 0, method,
                           0, 0x21, crc, cs, us, len(name), 0, 0, 0, 0, 0, local)
        out += name
    out += struct.pack("<4sHHHHIIH", EOCD_SIG, 0, 0, len(central), len(central),
                       len(out) - cd, cd, 0)
    return bytes(out)


def _entry_info(blob: bytes, idx: int) -> dict:
    pos = 0
    for i in range(idx + 1):
        name_len, extra_len = struct.unpack("<HH", blob[pos + 26:pos + 30])
        comp = struct.unpack("<I", blob[pos + 18:pos + 22])[0]
        data = pos + 30 + name_len + extra_len
        if i == idx:
            return {"local_offset": pos, "data_offset": data, "compressed": comp}
        pos = data + comp
    raise IndexError(idx)


def _cd_record(blob: bytes, idx: int) -> int:
    pos = blob.find(CD_SIG)
    for i in range(idx + 1):
        name_len, extra_len, comment_len = struct.unpack("<HHH", blob[pos + 28:pos + 34])
        if i == idx:
            return pos
        pos += 46 + name_len + extra_len + comment_len
    raise IndexError(idx)


def build_bad_samples() -> None:
    os.makedirs(BAD_DIR, exist_ok=True)

    def write(name: str, blob: bytes) -> None:
        path = os.path.join(BAD_DIR, name)
        with open(path, "wb") as f:
            f.write(blob)
        print(f"[bad] {name}: {len(blob):,} 字节")

    base = _small_zip([
        (b"page-a.bin", 0, b"A" * 4096, None),
        (b"page-b.bin", 8, _deflate(b"B" * 4096), (4096, b"B" * 4096)),
    ])

    # 1) 本地头魔数
    write("bad_magic.zip", b"X" + base[1:])
    # 2) 中心目录魔数
    blob = bytearray(base)
    cd = base.find(CD_SIG)
    blob[cd:cd + 4] = b"XX\x01\x02"
    write("bad_magic_cd.zip", bytes(blob))
    # 3) 文件截断（EOCD 缺失）
    write("truncated.zip", base[:-30])
    # 4) 数据区越过中心目录（声明压缩尺寸过大，本地头与目录同步）
    blob = bytearray(base)
    info = _entry_info(base, 1)
    huge = info["compressed"] + 10_000
    cd1 = _cd_record(base, 1)
    blob[cd1 + 20:cd1 + 24] = struct.pack("<I", huge)
    blob[info["local_offset"] + 18:info["local_offset"] + 22] = struct.pack("<I", huge)
    write("truncated_data.zip", bytes(blob))
    # 5) Stored 页 CRC 不符
    blob = bytearray(base)
    blob[_entry_info(base, 0)["data_offset"]] ^= 0xFF
    write("bad_crc_stored.zip", bytes(blob))
    # 6) Deflate 页损坏
    blob = bytearray(base)
    blob[_entry_info(base, 1)["data_offset"] + 3] ^= 0xFF
    write("bad_crc_deflate.zip", bytes(blob))
    # 7) 本地头 CRC 与中心目录不符
    blob = bytearray(base)
    blob[_entry_info(base, 0)["local_offset"] + 14] ^= 0x01
    write("bad_local_vs_cd.zip", bytes(blob))
    # 8) 两条目本地头重叠：另做一个两页内容完全相同的包，让第二条目的中心目录
    #    指向第一条目本地头；本地头校验（方法/CRC/尺寸）全部一致，只剩区间重叠可报。
    same = b"C" * 2048
    overlap_base = _small_zip([
        (b"page-c.bin", 0, same, None),
        (b"page-d.bin", 0, same, None),
    ])
    blob = bytearray(overlap_base)
    cd1 = _cd_record(overlap_base, 1)
    blob[cd1 + 42:cd1 + 46] = struct.pack("<I", _entry_info(overlap_base, 0)["local_offset"])
    write("overlap_entries.zip", bytes(blob))
    # 9) Deflate 解压长度超过声明（实际解压 8192，声明 4096）
    raw = b"Z" * 8192
    write("deflate_oversize.zip", _small_zip([
        (b"page.bin", 8, _deflate(raw), (4096, raw)),
    ]))
    # 10) Deflate 流结束后带尾字节（压缩尺寸包含 3 个 0x00）
    raw = b"T" * 4096
    write("deflate_trailing.zip", _small_zip([
        (b"page.bin", 8, _deflate(raw) + b"\x00\x00\x00", (4096, raw)),
    ]))


def main() -> int:
    os.makedirs(SAMPLE_DIR, exist_ok=True)
    print(f"[samples] 生成混合样包：{MIXED_PATH}")
    build_zip(MIXED_PATH)
    size = os.path.getsize(MIXED_PATH)
    print(f"[samples] 完成，压缩包 {size:,} 字节，展开 96 MiB，12 页")

    off = make_corrupt_copy(MIXED_PATH, CORRUPT_PATH)
    print(f"[samples] 损坏副本：{CORRUPT_PATH}（首张 Stored 页偏移 {off} 翻 1 字节）")

    print(f"[samples] 生成坏包样本：{BAD_DIR}")
    build_bad_samples()
    return 0


if __name__ == "__main__":
    sys.exit(main())
