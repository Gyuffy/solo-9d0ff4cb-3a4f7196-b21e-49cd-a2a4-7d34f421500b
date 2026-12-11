"""流式 ZIP 读取 / 重写工具（仅依赖标准库）。

设计约束：
- 输入 ZIP 不加密、无子目录，仅支持 Stored(0) 与 Deflate(8)；
- 全流程按 64 KiB 分块处理，整包大小不进入内存；
- 输出 ZIP 统一 UTF-8 页名，压缩方法与原始压缩字节原样复制，
  因此解压后的每页内容与原条目逐字节一致（CRC 也保持不变）。
"""

from __future__ import annotations

import os
import struct
import zlib
from dataclasses import dataclass

# ZIP 结构签名
LOCAL_FILE_SIG = b"PK\x03\x04"
CENTRAL_DIR_SIG = b"PK\x01\x02"
EOCD_SIG = b"PK\x05\x06"

SUPPORTED_ENCODINGS = ("gbk", "cp437")
METHOD_STORED = 0
METHOD_DEFLATED = 8
_SUPPORTED_METHODS = (METHOD_STORED, METHOD_DEFLATED)
MAX_NAME_BYTES = 65535
CHUNK_SIZE = 64 * 1024
# EOCD 固定部分 22 字节 + 注释最长 65535 字节
MAX_EOCD_SCAN = 22 + 65535
FLAG_UTF8 = 0x0800


class ZipError(Exception):
    """ZIP 结构性错误（坏包头、截断等），用户可见的中文说明。"""


class EntryError(Exception):
    """单个条目的数据错误（CRC 不符、Deflate 流损坏等）。"""

    def __init__(self, message: str, entry_index: int, name: str):
        super().__init__(message)
        self.entry_index = entry_index
        self.name = name


@dataclass
class Entry:
    """中心目录中的一个条目，记录重写所需的全部定位信息。"""

    index: int
    raw_name: bytes
    utf8_flagged: bool
    method: int
    crc32: int
    compressed_size: int
    uncompressed_size: int
    local_header_offset: int
    # 校验本地头后得到的数据区位置与长度（与中心目录的压缩尺寸一致）
    data_offset: int = 0

    @property
    def method_name(self) -> str:
        return "Stored" if self.method == METHOD_STORED else "Deflate"


def _read_exact(f, size: int, what: str) -> bytes:
    data = f.read(size)
    if len(data) != size:
        raise ZipError(f"{what}被截断：需要 {size} 字节，实际仅读到 {len(data)} 字节")
    return data


def _find_eocd(f) -> int:
    """在文件尾部扫描 EOCD 记录，返回其偏移。"""
    file_size = f.seek(0, os.SEEK_END)
    scan_size = min(file_size, MAX_EOCD_SCAN)
    f.seek(file_size - scan_size)
    tail = f.read(scan_size)
    pos = tail.rfind(EOCD_SIG)
    if pos < 0:
        raise ZipError("找不到 ZIP 结束记录（EOCD），文件不是有效的 ZIP 或已被截断")
    return file_size - scan_size + pos


def parse_zip(path: str) -> list[Entry]:
    """解析 ZIP 中心目录并校验每个本地文件头，返回条目列表。

    任何结构性问题都抛出 :class:`ZipError`。
    """
    file_size = os.path.getsize(path)
    if file_size < 22:
        raise ZipError("文件过小，不可能是完整的 ZIP（缺少结束记录）")

    with open(path, "rb") as f:
        eocd_offset = _find_eocd(f)
        f.seek(eocd_offset)
        eocd = f.read(22)
        if len(eocd) != 22 or eocd[:4] != EOCD_SIG:
            raise ZipError("ZIP 结束记录（EOCD）包头损坏")
        (
            _sig,
            _disk_no,
            _disk_with_cd,
            entries_on_disk,
            total_entries,
            _cd_size,
            cd_offset,
            comment_len,
        ) = struct.unpack("<4sHHHHIIH", eocd)

        # 不支持分卷 / ZIP64
        if _disk_no != 0 or _disk_with_cd != 0:
            raise ZipError("不支持分卷 ZIP（多磁盘归档）")
        if entries_on_disk != total_entries:
            raise ZipError("不支持分卷 ZIP（条目分布在多个磁盘上）")
        if total_entries == 0xFFFFFFFF or cd_offset == 0xFFFFFFFF:
            raise ZipError("不支持 ZIP64 格式归档")
        if total_entries == 0:
            raise ZipError("ZIP 中没有任何页条目")
        if eocd_offset + 22 + comment_len != file_size:
            raise ZipError("EOCD 注释长度与文件实际大小不符，归档可能已截断或损坏")
        if cd_offset >= file_size:
            raise ZipError("中心目录偏移超出文件范围，归档已截断")

        f.seek(cd_offset)
        entries: list[Entry] = []
        for idx in range(total_entries):
            header_pos = f.tell()
            header = f.read(46)
            if len(header) < 46:
                raise ZipError(f"第 {idx + 1} 个中心目录包头被截断")
            if header[:4] != CENTRAL_DIR_SIG:
                raise ZipError(
                    f"第 {idx + 1} 个中心目录包头签名损坏（应为 PK\\x01\\x02）"
                )
            (
                _sig,
                _ver_made,
                _ver_need,
                flags,
                method,
                _mod_time,
                _mod_date,
                crc32,
                comp_size,
                uncomp_size,
                name_len,
                extra_len,
                comment_len2,
                _disk_start,
                _internal_attr,
                _external_attr,
                local_offset,
            ) = struct.unpack("<4sHHHHHHIIIHHHHHII", header)

            if flags & 0x0001:
                raise ZipError(f"第 {idx + 1} 个条目已加密，本服务不接收加密 ZIP")
            if _disk_start != 0:
                raise ZipError("不支持分卷 ZIP（条目起始磁盘号非 0）")
            if method not in _SUPPORTED_METHODS:
                raise ZipError(
                    f"第 {idx + 1} 个条目使用了不支持的压缩方式（编码 {method}），"
                    "仅支持 Stored 与 Deflate"
                )
            if flags & 0x0008:
                raise ZipError(
                    f"第 {idx + 1} 个条目使用数据描述符（data descriptor），"
                    "本服务要求包头中包含完整尺寸与 CRC"
                )
            if name_len == 0:
                raise ZipError(f"第 {idx + 1} 个条目没有页名")
            if name_len > MAX_NAME_BYTES:
                raise ZipError(f"第 {idx + 1} 个条目页名超长")

            raw_name = _read_exact(f, name_len, f"第 {idx + 1} 个条目页名")
            if raw_name.endswith(b"/"):
                raise ZipError("本服务不接收含子目录的 ZIP，请上传仅包含页文件的扁平归档")
            if b"/" in raw_name or b"\\" in raw_name:
                raise ZipError("本服务不接收含子目录（路径分隔符）的 ZIP")
            if b"\x00" in raw_name:
                raise ZipError(f"第 {idx + 1} 个条目页名包含空字节，包头已损坏")

            # 额外字段与条目注释跳过（按长度读取，同时作为截断检查）
            if extra_len:
                _read_exact(f, extra_len, f"第 {idx + 1} 个条目额外字段")
            if comment_len2:
                _read_exact(f, comment_len2, f"第 {idx + 1} 个条目注释")

            if local_offset >= file_size:
                raise ZipError(f"第 {idx + 1} 个条目的本地头偏移超出文件范围，归档已截断")
            if comp_size > file_size:
                raise ZipError(f"第 {idx + 1} 个条目声明的压缩尺寸超出文件大小，归档已损坏")

            entries.append(
                Entry(
                    index=idx,
                    raw_name=raw_name,
                    utf8_flagged=bool(flags & FLAG_UTF8),
                    method=method,
                    crc32=crc32,
                    compressed_size=comp_size,
                    uncompressed_size=uncomp_size,
                    local_header_offset=local_offset,
                )
            )

        if f.tell() != eocd_offset:
            raise ZipError("中心目录实际长度与 EOCD 声明不符，归档结构已损坏")

        # 逐个校验本地文件头，并定位数据区
        _validate_local_headers(f, entries, file_size)

    return entries


def _validate_local_headers(f, entries: list[Entry], file_size: int) -> None:
    for e in entries:
        f.seek(e.local_header_offset)
        header = f.read(30)
        if len(header) != 30:
            raise ZipError(f"第 {e.index + 1} 个条目的本地文件头被截断")
        if header[:4] != LOCAL_FILE_SIG:
            raise ZipError(
                f"第 {e.index + 1} 个条目的本地文件头签名损坏（应为 PK\\x03\\x04）"
            )
        (
            _sig,
            _ver_need,
            local_flags,
            local_method,
            _time,
            _date,
            local_crc,
            local_comp,
            local_uncomp,
            local_name_len,
            local_extra_len,
        ) = struct.unpack("<4sHHHHHIIIHH", header)

        if local_flags & 0x0001:
            raise ZipError(f"第 {e.index + 1} 个条目已加密，本服务不接收加密 ZIP")
        if local_method != e.method:
            raise ZipError(
                f"第 {e.index + 1} 个条目的本地头压缩方式与中心目录不一致"
            )
        if local_crc != e.crc32 or local_comp != e.compressed_size or local_uncomp != e.uncompressed_size:
            raise ZipError(
                f"第 {e.index + 1} 个条目的本地头 CRC/尺寸与中心目录不一致，包头已损坏"
            )
        data_offset = e.local_header_offset + 30 + local_name_len + local_extra_len
        if data_offset + e.compressed_size > file_size:
            raise ZipError(f"第 {e.index + 1} 个条目的数据区超出文件末尾，归档已截断")
        e.data_offset = data_offset


def decode_name(entry: Entry, fallback_encoding: str) -> str:
    """按规则解码页名。

    带 UTF-8 标记的条目始终按 UTF-8 严格解码；
    其余条目使用用户选择的 GBK / CP437。
    """
    if entry.utf8_flagged:
        try:
            return entry.raw_name.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise ZipError(
                f"第 {entry.index + 1} 个条目声明为 UTF-8 页名但字节无法按 UTF-8 解码：{exc}"
            )
    if fallback_encoding not in SUPPORTED_ENCODINGS:
        raise ZipError(f"不支持的编码：{fallback_encoding}")
    return entry.raw_name.decode(fallback_encoding, errors="strict")


def verify_entries(path: str, entries: list[Entry], fallback_encoding: str) -> None:
    """流式校验全部条目的 CRC 与 Deflate 完整性。

    结构性错误抛 :class:`ZipError`；单条目数据错误收集后抛出，
    只要有任一条目失败，调用方就不得产出成品 ZIP。
    """
    failures: list[EntryError] = []
    with open(path, "rb") as f:
        for e in entries:
            try:
                display = _safe_display_name(e, fallback_encoding)
                f.seek(e.data_offset)
                remaining = e.compressed_size
                crc = 0
                if e.method == METHOD_STORED:
                    while remaining > 0:
                        chunk = f.read(min(CHUNK_SIZE, remaining))
                        if not chunk:
                            raise ZipError(
                                f"第 {e.index + 1} 个条目数据被截断，"
                                f"缺少 {remaining} 字节"
                            )
                        remaining -= len(chunk)
                        crc = zlib.crc32(chunk, crc)
                else:
                    decomp = zlib.decompressobj(-15)  # 原始 Deflate 流
                    uncomp_total = 0
                    while remaining > 0:
                        chunk = f.read(min(CHUNK_SIZE, remaining))
                        if not chunk:
                            raise ZipError(
                                f"第 {e.index + 1} 个条目压缩数据被截断，"
                                f"缺少 {remaining} 字节"
                            )
                        remaining -= len(chunk)
                        try:
                            out = decomp.decompress(chunk)
                        except zlib.error as exc:
                            raise EntryError(
                                f"Deflate 流损坏，无法解压：{exc}",
                                e.index,
                                display,
                            )
                        uncomp_total += len(out)
                        crc = zlib.crc32(out, crc)
                    try:
                        tail = decomp.flush()
                    except zlib.error as exc:
                        raise EntryError(
                            f"Deflate 流损坏，无法完成解压：{exc}",
                            e.index,
                            display,
                        )
                    uncomp_total += len(tail)
                    crc = zlib.crc32(tail, crc)
                    if not decomp.eof:
                        raise EntryError(
                            "Deflate 流提前结束，数据已损坏",
                            e.index,
                            display,
                        )
                    if uncomp_total != e.uncompressed_size:
                        raise EntryError(
                            f"解压后尺寸为 {uncomp_total} 字节，"
                            f"与包头声明的 {e.uncompressed_size} 字节不符",
                            e.index,
                            display,
                        )
                if crc != e.crc32:
                    raise EntryError(
                        f"CRC 校验不符：包头记录 0x{e.crc32:08X}，"
                        f"实际计算 0x{crc & 0xFFFFFFFF:08X}",
                        e.index,
                        display,
                    )
            except EntryError as exc:
                failures.append(exc)
            except ZipError as exc:
                # 截断属于整包级失败：直接终止，不产出成品
                raise
    if failures:
        raise EntryErrorGroup(failures)


def _safe_display_name(entry: Entry, fallback_encoding: str) -> str:
    try:
        return decode_name(entry, fallback_encoding)
    except (UnicodeDecodeError, ZipError):
        return f"<未解码字节 {entry.raw_name.hex()[:40]}>"


class EntryErrorGroup(Exception):
    """一个或多个条目数据校验失败。"""

    def __init__(self, failures: list[EntryError]):
        self.failures = failures
        super().__init__("; ".join(str(x) for x in failures))


def validate_new_name(name: str, index: int) -> str | None:
    """校验用户提交的新页名，返回错误说明或 None。"""
    if name == "":
        return f"第 {index + 1} 页的新页名不能为空"
    if "\x00" in name:
        return f"第 {index + 1} 页的页名不能包含空字节"
    if "/" in name or "\\" in name:
        return f"第 {index + 1} 页的页名不能包含路径分隔符（/ 或 \\）"
    if len(name.encode("utf-8")) > MAX_NAME_BYTES:
        return f"第 {index + 1} 页的 UTF-8 页名超过 {MAX_NAME_BYTES} 字节上限"
    return None


def write_utf8_zip(
    src_path: str,
    entries: list[Entry],
    new_names: list[str],
    dst_path: str,
) -> None:
    """以流式方式重写 ZIP：新页名统一 UTF-8，压缩数据原样搬运。"""
    if len(entries) != len(new_names):
        raise ZipError("内部错误：条目数与新页名数不一致")
    encoded_names = [n.encode("utf-8") for n in new_names]
    for i, raw in enumerate(encoded_names):
        if len(raw) > MAX_NAME_BYTES:
            raise ZipError(f"第 {i + 1} 页的 UTF-8 页名超长")

    central_records: list[tuple[Entry, bytes, int]] = []
    with open(src_path, "rb") as src, open(dst_path, "wb") as dst:
        for entry, name_bytes in zip(entries, encoded_names):
            new_offset = dst.tell()
            local_header = struct.pack(
                "<4sHHHHHIIIHH",
                LOCAL_FILE_SIG,
                20,                      # 解压所需版本
                FLAG_UTF8,               # 统一标记 UTF-8
                entry.method,
                0,                       # DOS 时间
                0x21,                    # DOS 日期（1980-01-01）
                entry.crc32,
                entry.compressed_size,
                entry.uncompressed_size,
                len(name_bytes),
                0,                       # 无额外字段
            )
            dst.write(local_header)
            dst.write(name_bytes)

            # 压缩字节原样复制（Stored / Deflate 均适用），CRC 保持不变
            src.seek(entry.data_offset)
            remaining = entry.compressed_size
            while remaining > 0:
                chunk = src.read(min(CHUNK_SIZE, remaining))
                if not chunk:
                    raise ZipError(
                        f"第 {entry.index + 1} 个条目数据被截断，转换中止"
                    )
                remaining -= len(chunk)
                dst.write(chunk)

            central_records.append((entry, name_bytes, new_offset))

        cd_offset = dst.tell()
        for entry, name_bytes, new_offset in central_records:
            cd_header = struct.pack(
                "<4sHHHHHHIIIHHHHHII",
                CENTRAL_DIR_SIG,
                0x0314,                  # 类 Unix / 版本 20
                20,
                FLAG_UTF8,
                entry.method,
                0,
                0x21,
                entry.crc32,
                entry.compressed_size,
                entry.uncompressed_size,
                len(name_bytes),
                0,
                0,
                0,
                0,
                0,
                new_offset,
            )
            dst.write(cd_header)
            dst.write(name_bytes)
        cd_size = dst.tell() - cd_offset

        eocd = struct.pack(
            "<4sHHHHIIH",
            EOCD_SIG,
            0,
            0,
            len(entries),
            len(entries),
            cd_size,
            cd_offset,
            0,
        )
        dst.write(eocd)
        dst.flush()
        os.fsync(dst.fileno())
