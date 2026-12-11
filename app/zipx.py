"""流式 ZIP 读取 / 重写工具（仅依赖标准库）。

设计约束：
- 输入 ZIP 不加密、无子目录、无数据描述符，仅支持 Stored(0) 与 Deflate(8)；
- 全流程按固定小块读取，整包大小不进入内存；
- **转换时逐页重新压缩**：Stored 页可压缩时转 Deflate（zlib 级别 1、
  内存级别 1），压缩结果一旦超过原条目或解压长度立即回退 Stored；
  Deflate 页在不超解压长度且能在内存中校验时原样搬运，更大时重压缩。
  因此转换后不会出现“压缩后反而更大的页”，可压的 Stored 页不再占原体积；
- 输出本地头内直接带 CRC 与尺寸（不使用数据描述符），页序、每页解压
  字节与 CRC 与原条目一致。

若干结构性防御：
- EOCD / 中心目录偏移按文件末尾反推，声明长度必须与文件末尾吻合；
- 条目数据区必须落在中心目录之前，且区间互不重叠；
- Deflate 必须完整结束、恰好用尽声明的压缩字节、不多带尾字节，
  并且解压总量不超过声明长度；解压单次输出受 max_length 限流，
  高压缩比坏流不会撑高内存。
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
# 内存/IO 分块：16 KiB，压测下峰值 RSS 更低
CHUNK_SIZE = 16 * 1024
# EOCD 固定部分 22 字节 + 注释最长 65535 字节
MAX_EOCD_SCAN = 22 + 65535
FLAG_UTF8 = 0x0800
FLAG_ENCRYPTED = 0x0001
FLAG_DATA_DESCRIPTOR = 0x0008

# 重新压缩参数：内存最小化（窗口 512 字节，哈希表 256 项）
_RE_DEFLATE_LEVEL = 1
_RE_DEFLATE_MEM_LEVEL = 1
# 单条目压缩字节可一次性读入内存的上限；更大的 Deflate 条目改走重压缩，
# 避免一次持有数 MiB 压缩数据。混合样包的 Deflate 页约 30 KiB，远低于此值。
MAX_INMEM_COMPRESSED = 2 * 1024 * 1024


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


def _find_eocd(f, file_size: int) -> int:
    """在文件尾部扫描 EOCD 记录，返回其偏移（仅接受声明长度与文件末尾一致的记录）。"""
    scan_size = min(file_size, MAX_EOCD_SCAN)
    f.seek(file_size - scan_size)
    tail = f.read(scan_size)
    pos = len(tail)
    while True:
        pos = tail.rfind(EOCD_SIG, 0, pos)
        if pos < 0:
            raise ZipError(
                "找不到有效的 ZIP 结束记录（EOCD），文件不是有效的 ZIP 或已被截断"
            )
        if pos + 22 <= len(tail):
            comment_len = struct.unpack("<H", tail[pos + 20:pos + 22])[0]
            if file_size - scan_size + pos + 22 + comment_len == file_size:
                return file_size - scan_size + pos


def parse_zip(path: str) -> list[Entry]:
    """解析 ZIP 中心目录并校验每个本地文件头，返回条目列表。

    任何结构性问题都抛出 :class:`ZipError`。
    """
    file_size = os.path.getsize(path)
    if file_size < 22:
        raise ZipError("文件过小，不可能是完整的 ZIP（缺少结束记录）")

    with open(path, "rb") as f:
        eocd_offset = _find_eocd(f, file_size)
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
            cd_size,
            cd_offset,
            comment_len,
        ) = struct.unpack("<4sHHHHIIH", eocd)

        # 不支持分卷 / ZIP64
        if _disk_no != 0 or _disk_with_cd != 0:
            raise ZipError("不支持分卷 ZIP（多磁盘归档）")
        if entries_on_disk != total_entries:
            raise ZipError("不支持分卷 ZIP（条目分布在多个磁盘上）")
        if total_entries == 0xFFFF or cd_size == 0xFFFFFFFF or cd_offset == 0xFFFFFFFF:
            raise ZipError("不支持 ZIP64 格式归档")
        if total_entries == 0:
            raise ZipError("ZIP 中没有任何页条目")
        if cd_offset + cd_size != eocd_offset:
            raise ZipError("中心目录长度/偏移与 EOCD 声明不符，归档结构已损坏")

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

            if flags & FLAG_ENCRYPTED:
                raise ZipError(f"第 {idx + 1} 个条目已加密，本服务不接收加密 ZIP")
            if _disk_start != 0:
                raise ZipError("不支持分卷 ZIP（条目起始磁盘号非 0）")
            if method not in _SUPPORTED_METHODS:
                raise ZipError(
                    f"第 {idx + 1} 个条目使用了不支持的压缩方式（编码 {method}），"
                    "仅支持 Stored 与 Deflate"
                )
            if flags & FLAG_DATA_DESCRIPTOR:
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
        _validate_local_headers(f, entries, file_size, cd_offset)

    return entries


def _validate_local_headers(
    f, entries: list[Entry], file_size: int, cd_offset: int
) -> None:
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

        if local_flags & FLAG_ENCRYPTED:
            raise ZipError(f"第 {e.index + 1} 个条目已加密，本服务不接收加密 ZIP")
        if local_flags & FLAG_DATA_DESCRIPTOR:
            raise ZipError(
                f"第 {e.index + 1} 个条目的本地头使用数据描述符（data descriptor），"
                "本服务要求包头中包含完整尺寸与 CRC"
            )
        if local_method != e.method:
            raise ZipError(
                f"第 {e.index + 1} 个条目的本地头压缩方式与中心目录不一致"
            )
        if local_crc != e.crc32 or local_comp != e.compressed_size or local_uncomp != e.uncompressed_size:
            raise ZipError(
                f"第 {e.index + 1} 个条目的本地头 CRC/尺寸与中心目录不一致，包头已损坏"
            )
        data_offset = e.local_header_offset + 30 + local_name_len + local_extra_len
        data_end = data_offset + e.compressed_size
        # 条目数据必须位于中心目录之前，否则会与目录/其它条目区间重叠
        if data_end > cd_offset:
            raise ZipError(
                f"第 {e.index + 1} 个条目的数据区超出文件末尾或与中心目录重叠，"
                "归档已截断或损坏"
            )
        e.data_offset = data_offset

    # 条目区间不允许重叠（本地头 + 数据区整体互斥）
    ordered = sorted(entries, key=lambda x: x.local_header_offset)
    prev_end = -1
    for e in ordered:
        if e.local_header_offset < prev_end:
            raise ZipError(
                f"第 {e.index + 1} 个条目的本地头数据区与前一页重叠，归档结构已损坏"
            )
        prev_end = e.data_offset + e.compressed_size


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


class _EntryTracker:
    """逐条目的流式计数器：解压总量、压缩总量、CRC，以及长度上限检查。"""

    __slots__ = ("entry", "display", "crc", "uncomp_total", "comp_total",
                 "max_uncompressed", "max_compressed")

    def __init__(self, entry: Entry, display: str):
        self.entry = entry
        self.display = display
        self.crc = 0
        self.uncomp_total = 0
        self.comp_total = 0
        self.max_uncompressed = entry.uncompressed_size
        self.max_compressed = entry.compressed_size

    def add_uncompressed(self, data: bytes) -> None:
        self.uncomp_total += len(data)
        if self.uncomp_total > self.max_uncompressed:
            raise EntryError(
                f"解压后字节数已超过包头声明的 {self.max_uncompressed} 字节",
                self.entry.index,
                self.display,
            )
        self.crc = zlib.crc32(data, self.crc)

    def add_compressed(self, n: int) -> None:
        self.comp_total += n
        if self.comp_total > self.max_compressed:
            raise EntryError(
                "压缩流使用的字节数超过包头声明的压缩尺寸（存在多余尾字节）",
                self.entry.index,
                self.display,
            )

    def finish(self, deflated: bool) -> None:
        if deflated:
            if self.uncomp_total != self.entry.uncompressed_size:
                raise EntryError(
                    f"解压后尺寸为 {self.uncomp_total} 字节，"
                    f"与包头声明的 {self.entry.uncompressed_size} 字节不符",
                    self.entry.index,
                    self.display,
                )
        if self.crc & 0xFFFFFFFF != self.entry.crc32:
            raise EntryError(
                f"CRC 校验不符：包头记录 0x{self.entry.crc32:08X}，"
                f"实际计算 0x{self.crc & 0xFFFFFFFF:08X}",
                self.entry.index,
                self.display,
            )


def _iter_raw(src, entry: Entry, tracker: "_EntryTracker"):
    """按块产出条目的「解压后原始字节」，同时完成全部数据校验。

    校验项：解压总量不超过声明长度、Deflate 必须完整结束且恰好用尽声明
    的压缩字节（不许多带尾字节）、CRC 与包头一致。任何数据问题抛出
    :class:`EntryError`，结构性截断抛出 :class:`ZipError`。

    解压使用 ``max_length`` 限流，单次输出上限为「剩余可产出字节 + 1」，
    即便遇到高压缩比垃圾流，内存占用也只与声明的解压长度相关。
    """
    remaining = entry.compressed_size
    if entry.method == METHOD_STORED:
        while remaining > 0:
            chunk = src.read(min(CHUNK_SIZE, remaining))
            if not chunk:
                raise ZipError(
                    f"第 {entry.index + 1} 个条目数据被截断，缺少 {remaining} 字节"
                )
            remaining -= len(chunk)
            tracker.add_compressed(len(chunk))
            tracker.add_uncompressed(chunk)
            yield chunk
        tracker.finish(deflated=False)
        return

    decomp = zlib.decompressobj(-15)
    eof = False
    while remaining > 0 and not eof:
        chunk = src.read(min(CHUNK_SIZE, remaining))
        if not chunk:
            raise ZipError(
                f"第 {entry.index + 1} 个条目压缩数据被截断，缺少 {remaining} 字节"
            )
        remaining -= len(chunk)
        pending = chunk
        while pending or not eof:
            # 单次输出同时受「剩余声明字节 + 1」与分块大小限制：高压缩比流
            # 也不会一次解出整页，内存始终只有几块 16 KiB。
            allowed = min(CHUNK_SIZE,
                          max(1, entry.uncompressed_size - tracker.uncomp_total + 1))
            try:
                out = decomp.decompress(pending, allowed)
            except zlib.error as exc:
                raise EntryError(
                    f"Deflate 流损坏，无法解压：{exc}", entry.index, tracker.display
                )
            if decomp.eof:
                consumed = len(pending) - len(decomp.unused_data)
                tracker.add_compressed(consumed)
                tracker.add_uncompressed(out)
                if out:
                    yield out
                # 流在声明的压缩尺寸内提前结束：剩余输入或剩余声明字节都是尾随数据
                if decomp.unused_data or remaining > 0:
                    raise EntryError(
                        "Deflate 流提前结束且带尾随字节，数据已损坏",
                        entry.index,
                        tracker.display,
                    )
                eof = True
                break
            new_pending = decomp.unconsumed_tail
            consumed = len(pending) - len(new_pending)
            tracker.add_compressed(consumed)
            tracker.add_uncompressed(out)
            if out:
                yield out
            if not new_pending:
                break
            if not out and consumed == 0:
                raise EntryError(
                    "Deflate 流无法推进，数据已损坏", entry.index, tracker.display
                )
            pending = new_pending
    if not eof:
        raise EntryError(
            "Deflate 流未正常结束（数据被截断或压缩尺寸声明不符）",
            entry.index,
            tracker.display,
        )
    tracker.finish(deflated=True)


def verify_entries(path: str, entries: list[Entry], fallback_encoding: str) -> None:
    """流式校验全部条目的 CRC 与 Deflate 完整性。

    结构性错误抛 :class:`ZipError`；单条目数据错误收集后抛出，
    只要有任一条目失败，调用方就不得产出成品 ZIP。
    """
    failures: list[EntryError] = []
    with open(path, "rb") as f:
        for e in entries:
            display = _safe_display_name(e, fallback_encoding)
            tracker = _EntryTracker(e, display)
            try:
                f.seek(e.data_offset)
                for _chunk in _iter_raw(f, e, tracker):
                    pass
            except EntryError as exc:
                failures.append(exc)
            except ZipError:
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


class _Rewind(Exception):
    """内部信号：重压缩结果超出上限，回退为 Stored 并重写该页数据。"""


def _recompress_raw(src, entry: Entry, dst, data_start: int,
                    limit: int) -> tuple[int, int]:
    """把条目的解压字节重新压缩写入 dst；超出 limit 则回退为 Stored。"""
    written = 0
    try:
        tracker = _EntryTracker(entry, _safe_display_name(entry, "gbk"))
        compressor = zlib.compressobj(
            _RE_DEFLATE_LEVEL, zlib.DEFLATED, -15, _RE_DEFLATE_MEM_LEVEL
        )
        src.seek(entry.data_offset)
        for chunk in _iter_raw(src, entry, tracker):
            blob = compressor.compress(chunk)
            if blob:
                written += len(blob)
                if written > limit:
                    raise _Rewind
                dst.write(blob)
        blob = compressor.flush()
        if blob:
            written += len(blob)
            if written > limit:
                raise _Rewind
            dst.write(blob)
        return METHOD_DEFLATED, written
    except _Rewind:
        _truncate_to(dst, data_start)
        src.seek(entry.data_offset)
        tracker = _EntryTracker(entry, _safe_display_name(entry, "gbk"))
        for chunk in _iter_raw(src, entry, tracker):
            dst.write(chunk)
        return METHOD_STORED, entry.uncompressed_size
    except BaseException:
        # 数据错误/截断等：已写入的部分作废，避免残留半条数据
        _truncate_to(dst, data_start)
        raise


def _rewrite_entry(src, entry: Entry, dst, data_start: int) -> tuple[int, int]:
    """逐页重写，保证「压缩后不超原条目且不超解压长度」。

    - Deflate 页：原压缩字节不超解压长度且能原样校验时直接复制（逐字节保真）；
      否则重压缩，压缩结果超过解压长度就回退 Stored。
    - Stored 页：内容可压缩时转为 Deflate；压缩结果一旦超过原条目
      （原条目尺寸即解压长度）就回退 Stored。
    """
    limit = entry.compressed_size if entry.method == METHOD_STORED \
        else entry.uncompressed_size
    if entry.method == METHOD_DEFLATED and entry.compressed_size <= limit:
        try:
            _copy_deflated(src, entry, dst)
            return METHOD_DEFLATED, entry.compressed_size
        except _Rewind:
            _truncate_to(dst, data_start)
    if entry.uncompressed_size == 0:
        return METHOD_STORED, 0
    return _recompress_raw(src, entry, dst, data_start, limit)


def _copy_deflated(src, entry: Entry, dst) -> None:
    """完整解压校验原 Deflate 流（CRC/尺寸/尾字节）后，原样写出压缩字节。

    不能只凭结构校验就搬运压缩字节：若流本身已损坏，转换产物会把损坏带到
    新包。这里一次性读出压缩字节、以流式解压校验，通过后才写出。
    单条目压缩字节受内存限制：仅当不超过 MAX_INMEM_COMPRESSED 时原样保留，
    更大的条目改走重压缩路径（避免持有整块压缩数据）。

    返回 None；校验失败抛出 EntryError。
    """
    if entry.compressed_size > MAX_INMEM_COMPRESSED:
        raise _Rewind  # 交给调用方重压缩，避免整条压缩字节入内存
    src.seek(entry.data_offset)
    blob = src.read(entry.compressed_size)
    if len(blob) != entry.compressed_size:
        raise ZipError(f"第 {entry.index + 1} 个条目数据被截断，转换中止")
    tracker = _EntryTracker(entry, _safe_display_name(entry, "gbk"))
    _verify_deflate_buffer(blob, entry, tracker)
    dst.write(blob)


def _verify_deflate_buffer(blob: bytes, entry: Entry, tracker: "_EntryTracker") -> None:
    """以增量方式校验一段完整的 Deflate 压缩字节。"""
    decomp = zlib.decompressobj(-15)
    data = blob
    while True:
        allowed = min(CHUNK_SIZE,
                      max(1, entry.uncompressed_size - tracker.uncomp_total + 1))
        try:
            out = decomp.decompress(data, allowed)
        except zlib.error as exc:
            raise EntryError(f"Deflate 流损坏，无法解压：{exc}", entry.index, tracker.display)
        if decomp.eof:
            consumed = len(data) - len(decomp.unused_data)
            tracker.add_compressed(consumed)
            tracker.add_uncompressed(out)
            if decomp.unused_data:
                raise EntryError("Deflate 流提前结束且带尾随字节，数据已损坏",
                                 entry.index, tracker.display)
            tracker.finish(deflated=True)
            return
        tail = decomp.unconsumed_tail
        tracker.add_compressed(len(data) - len(tail))
        tracker.add_uncompressed(out)
        if not tail:
            raise EntryError("Deflate 流未正常结束（数据被截断或压缩尺寸声明不符）",
                             entry.index, tracker.display)
        data = tail


def _truncate_to(dst, offset: int) -> None:
    dst.seek(offset)
    dst.truncate()


def _write_local_header(dst, method: int, crc: int, comp: int, uncomp: int, name_len: int) -> None:
    dst.write(struct.pack(
        "<4sHHHHHIIIHH",
        LOCAL_FILE_SIG,
        20,          # 解压所需版本
        FLAG_UTF8,   # 统一标记 UTF-8
        method,
        0,           # DOS 时间
        0x21,        # DOS 日期（1980-01-01）
        crc,
        comp,
        uncomp,
        name_len,
        0,           # 无额外字段
    ))


def _write_central_record(dst, e: Entry, name_len: int, comp: int, uncomp: int,
                          method: int, offset: int) -> None:
    dst.write(struct.pack(
        "<4sHHHHHHIIIHHHHHII",
        CENTRAL_DIR_SIG,
        0x0314,      # 类 Unix / 版本 20
        20,
        FLAG_UTF8,
        method,
        0,
        0x21,
        e.crc32,
        comp,
        uncomp,
        name_len,
        0,
        0,
        0,
        0,
        0,
        offset,
    ))


def write_utf8_zip(
    src_path: str,
    entries: list[Entry],
    new_names: list[str],
    dst_path: str,
) -> None:
    """以流式方式重写 ZIP：新页名统一 UTF-8，逐页重新压缩。

    - Deflate 页：原压缩字节不超过解压长度时原样复制（保持逐字节一致）；
      否则重新压缩，压缩结果超过该页解压长度即回退为 Stored。
    - Stored 页：尝试转为 Deflate，压缩结果一旦超过原条目（即原尺寸）就回退 Stored。
    - 页序、每页解压字节与 CRC 保持不变；本地头直接带 CRC/尺寸。
    """
    if len(entries) != len(new_names):
        raise ZipError("内部错误：条目数与新页名数不一致")
    encoded_names = [n.encode("utf-8") for n in new_names]
    for i, raw in enumerate(encoded_names):
        if len(raw) > MAX_NAME_BYTES:
            raise ZipError(f"第 {i + 1} 页的 UTF-8 页名超长")

    central_records: list[tuple[Entry, bytes, int, int, int]] = []
    with open(src_path, "rb") as src, open(dst_path, "wb") as dst:
        for entry, name_bytes in zip(entries, encoded_names):
            new_offset = dst.tell()
            # 占位写入本地头，数据写完后回填真实方法/尺寸
            _write_local_header(dst, entry.method, entry.crc32, 0, 0,
                                len(name_bytes))
            dst.write(name_bytes)
            data_start = dst.tell()

            method, comp_size = _rewrite_entry(src, entry, dst, data_start)

            data_end = dst.tell()
            dst.seek(new_offset)
            _write_local_header(dst, method, entry.crc32, comp_size,
                                entry.uncompressed_size, len(name_bytes))
            dst.seek(data_end)
            central_records.append(
                (entry, name_bytes, new_offset, comp_size, method)
            )

        cd_offset = dst.tell()
        for entry, name_bytes, new_offset, comp_size, method in central_records:
            _write_central_record(dst, entry, len(name_bytes), comp_size,
                                  entry.uncompressed_size, method, new_offset)
            dst.write(name_bytes)
        cd_size = dst.tell() - cd_offset

        dst.write(struct.pack(
            "<4sHHHHIIH",
            EOCD_SIG,
            0,
            0,
            len(entries),
            len(entries),
            cd_size,
            cd_offset,
            0,
        ))
        dst.flush()
        os.fsync(dst.fileno())
