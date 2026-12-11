#!/usr/bin/env python3
"""生成需求约定的两份样包。

样包一（samples/sample_gbk_96MiB.zip）：
- 展开后 12 页 × 8 MiB = 96 MiB（精确 100,663,296 字节）；
- 页名按 GBK 编码且不置 UTF-8 标志位，模拟旧光盘 ZIP；
- 第 6、7 页页名完全相同但内容不同（典型重名场景）；
- Stored 与 Deflate 混合（末页为 Stored，便于损坏后产生 CRC 不符）。

样包二（samples/sample_gbk_96MiB_corrupt.zip）：
- 为样包一的副本，末页压缩数据翻转一个字节，触发 CRC 不符；
- 包头与目录结构完好，仅数据区损坏。

全程分块生成与压缩，脚本自身内存占用与页大小无关。
"""

from __future__ import annotations

import os
import struct
import sys
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SAMPLE_DIR = os.path.join(ROOT, "samples")
GOOD_PATH = os.path.join(SAMPLE_DIR, "sample_gbk_96MiB.zip")
BAD_PATH = os.path.join(SAMPLE_DIR, "sample_gbk_96MiB_corrupt.zip")

PAGE_SIZE = 8 * 1024 * 1024
PAGE_COUNT = 12
CHUNK = 64 * 1024

# (页名, 压缩方式)；第 6、7 页同名
PAGE_SPECS = [
    ("档案-001-封面.txt", 8),
    ("档案-002-目录.txt", 8),
    ("档案-003-正文.txt", 8),    # 03
    ("档案-004-附图.txt", 8),    # 04
    ("档案-005-附录.txt", 8),    # 05
    ("重名页.txt", 8),           # 06 —— 同名页 A
    ("重名页.txt", 0),           # 07 —— 同名页 B（Stored，内容不同）
    ("档案-008-索引.txt", 8),    # 08
    ("档案-009-勘误.txt", 8),    # 09
    ("档案-010-封底.txt", 8),    # 10
    ("档案-011-校验.txt", 8),    # 11
    ("末页-损坏目标.bin", 0),    # 12 Stored
]

LOCAL_SIG = b"PK\x03\x04"
CD_SIG = b"PK\x01\x02"
EOCD_SIG = b"PK\x05\x06"


def pseudo_bytes(page_index: int, offset: int, size: int) -> bytes:
    """确定性伪随机字节；LCG 逐字节生成，Deflate 压缩后约 86% 原大小。"""
    state = (page_index * 0x9E3779B1 + offset) & 0xFFFFFFFF
    out = bytearray(size)
    for i in range(size):
        state = (state * 1103515245 + 12345) & 0xFFFFFFFF
        out[i] = (state >> 16) & 0xFF
    return bytes(out)


def iter_page_chunks(page_index: int):
    remaining = PAGE_SIZE
    offset = 0
    while remaining:
        n = min(CHUNK, remaining)
        yield pseudo_bytes(page_index, offset, n)
        offset += n
        remaining -= n


def build_good_zip(path: str) -> None:
    central = []
    with open(path, "wb") as z:
        for idx, (name, method) in enumerate(PAGE_SPECS):
            name_bytes = name.encode("gbk")
            crc = 0
            if method == 0:
                comp_size = PAGE_SIZE
                uncomp_size = PAGE_SIZE
                data_offset_placeholder = z.tell()
                z.write(struct.pack(
                    "<4sHHHHHIIIHH",
                    LOCAL_SIG, 20, 0, method, 0, 0x21,
                    0, 0, 0, len(name_bytes), 0,
                ))
                z.write(name_bytes)
                data_start = z.tell()
                for chunk in iter_page_chunks(idx):
                    crc = zlib.crc32(chunk, crc)
                    z.write(chunk)
            else:
                compressor = zlib.compressobj(6, zlib.DEFLATED, -15)
                comp_parts = bytearray()
                uncomp_size = 0
                for chunk in iter_page_chunks(idx):
                    crc = zlib.crc32(chunk, crc)
                    uncomp_size += len(chunk)
                    comp_parts += compressor.compress(chunk)
                comp_parts += compressor.flush()
                comp_size = len(comp_parts)
                z.write(struct.pack(
                    "<4sHHHHHIIIHH",
                    LOCAL_SIG, 20, 0, method, 0, 0x21,
                    crc, comp_size, uncomp_size, len(name_bytes), 0,
                ))
                z.write(name_bytes)
                data_start = z.tell()
                z.write(bytes(comp_parts))

            local_offset = data_start - 30 - len(name_bytes)
            central.append((name_bytes, method, crc, comp_size, uncomp_size, local_offset))

            # Stored 分支的本地头 CRC/尺寸需要回填
            if method == 0:
                here = z.tell()
                z.seek(local_offset + 14)
                z.write(struct.pack("<III", crc, comp_size, uncomp_size))
                z.seek(here)

        cd_offset = z.tell()
        for name_bytes, method, crc, comp_size, uncomp_size, local_offset in central:
            z.write(struct.pack(
                "<4sHHHHHHIIIHHHHHII",
                CD_SIG, 0x0314, 20, 0, method, 0, 0x21,
                crc, comp_size, uncomp_size,
                len(name_bytes), 0, 0, 0, 0, 0, local_offset,
            ))
            z.write(name_bytes)
        cd_size = z.tell() - cd_offset
        z.write(struct.pack(
            "<4sHHHHIIH",
            EOCD_SIG, 0, 0, len(central), len(central),
            cd_size, cd_offset, 0,
        ))
        z.flush()
        os.fsync(z.fileno())


def make_corrupt_copy(src: str, dst: str) -> None:
    """末页为最后一个本地条目；翻转其数据区第一个字节制造 CRC 不符。"""
    with open(src, "rb") as f:
        data_end = os.path.getsize(src)
        # 从中心目录拿到最后条目的本地头偏移
        f.seek(max(0, data_end - (22 + 65535)))
        tail = f.read()
        eocd = tail.rfind(EOCD_SIG)
        eocd_abs = data_end - len(tail) + eocd
        f.seek(eocd_abs + 16)
        cd_offset, = struct.unpack("<I", f.read(4))
        f.seek(cd_offset)
        last_local_offset = None
        count = None
        while True:
            sig = f.read(4)
            if sig != CD_SIG:
                break
            header = f.read(42)
            (
                _ver_made, _ver_need, _flags, _method, _t, _d, _crc,
                _cs, _us, name_len, extra_len, comment_len,
                _disk, _ia, _ea, local_offset,
            ) = struct.unpack("<HHHHHHIIIHHHHHII", header)
            f.seek(name_len + extra_len + comment_len, 1)
            last_local_offset = local_offset
        f.seek(last_local_offset + 26)
        name_len, extra_len = struct.unpack("<HH", f.read(4))
        data_abs = last_local_offset + 30 + name_len + extra_len

        with open(dst, "wb") as out:
            f.seek(0)
            while True:
                chunk = f.read(CHUNK)
                if not chunk:
                    break
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())

    with open(dst, "r+b") as out:
        out.seek(data_abs)
        first = out.read(1)
        out.seek(data_abs)
        out.write(bytes([first[0] ^ 0xFF]))
        out.flush()
        os.fsync(out.fileno())
    print(f"[samples] 已在末页数据区偏移 {data_abs} 翻转字节 0x{first[0]:02X} -> "
          f"0x{first[0] ^ 0xFF:02X}")


def main() -> int:
    os.makedirs(SAMPLE_DIR, exist_ok=True)
    print(f"[samples] 生成正常样包：{GOOD_PATH}")
    build_good_zip(GOOD_PATH)
    good_size = os.path.getsize(GOOD_PATH)
    print(f"[samples] 完成，压缩包 {good_size:,} 字节，展开 {PAGE_COUNT * PAGE_SIZE:,} 字节（96 MiB）")

    print(f"[samples] 生成末页损坏副本：{BAD_PATH}")
    make_corrupt_copy(GOOD_PATH, BAD_PATH)
    print(f"[samples] 完成，损坏包 {os.path.getsize(BAD_PATH):,} 字节")
    return 0


if __name__ == "__main__":
    sys.exit(main())
