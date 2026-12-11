#!/usr/bin/env python3
"""端到端 / 单元测试（纯标准库）。

覆盖：
- 正常样包：解析、GBK 解码、重名检测、转换后逐字节内容一致 + UTF-8 标记；
- 损坏样包：CRC 不符被拒绝，且无成品；
- 坏包头、截断、加密、子目录、不支持压缩方式、数据描述符等拒绝路径；
- multipart 解析器的基本功能；
- WSGI 全流程（上传 -> 改名 -> 下载）。
"""

from __future__ import annotations

import io
import os
import shutil
import struct
import sys
import tempfile
import unittest
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import zipx  # noqa: E402
from app.multipart import MultipartError, parse_multipart  # noqa: E402
from app.webapp import Application  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GOOD_SAMPLE = os.path.join(ROOT, "samples", "sample_mixed_96MiB.zip")
BAD_SAMPLE = os.path.join(ROOT, "samples", "sample_mixed_96MiB_corrupt.zip")
BAD_DIR = os.path.join(ROOT, "samples", "bad")

LOCAL_SIG = b"PK\x03\x04"
CD_SIG = b"PK\x01\x02"
EOCD_SIG = b"PK\x05\x06"


def make_zip(path: str, entries: list[dict], cd_flags_extra: dict | None = None,
             corrupt_local: bool = False, truncate: int | None = None):
    """用手工方式构造 ZIP，便于精确制造各种损坏。

    entries: [{"name": bytes, "data": bytes, "method": 0|8, "flag": int}]
    """
    central = []
    corrupt_at = None
    with open(path, "wb") as z:
        for e in entries:
            name = e["name"]
            data = e["data"]
            method = e.get("method", 0)
            flag = e.get("flag", 0)
            crc = zlib.crc32(data) & 0xFFFFFFFF
            if method == 8:
                co = zlib.compressobj(6, zlib.DEFLATED, -15)
                blob = co.compress(data) + co.flush()
            else:
                blob = data
            local_offset = z.tell()
            z.write(struct.pack("<4sHHHHHIIIHH",
                                LOCAL_SIG, 20, flag, method, 0, 0x21,
                                crc, len(blob), len(data), len(name), 0))
            z.write(name)
            data_start = z.tell()
            z.write(blob)
            if corrupt_local and corrupt_at is None:
                corrupt_at = data_start
            central.append((name, flag, method, crc, len(blob), len(data), local_offset))

        cd_offset = z.tell()
        for name, flag, method, crc, cs, us, local_offset in central:
            z.write(struct.pack("<4sHHHHHHIIIHHHHHII",
                                CD_SIG, 0x0314, 20, flag, method, 0, 0x21,
                                crc, cs, us, len(name), 0, 0, 0, 0, 0, local_offset))
            z.write(name)
        cd_size = z.tell() - cd_offset
        n = len(central)
        z.write(struct.pack("<4sHHHHIIH", EOCD_SIG, 0, 0, n, n, cd_size, cd_offset, 0))
    if corrupt_at is not None:
        with open(path, "r+b") as f:
            f.seek(corrupt_at)
            b = f.read(1)
            f.seek(corrupt_at)
            f.write(bytes([b[0] ^ 0xFF]))
    if truncate is not None:
        size = os.path.getsize(path)
        with open(path, "r+b") as f:
            f.truncate(size - truncate)


class ZipxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="zipx-test-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _p(self, name):
        return os.path.join(self.tmp, name)

    def test_good_sample_parse_and_decode(self):
        entries = zipx.parse_zip(GOOD_SAMPLE)
        self.assertEqual(len(entries), 12)
        names = [zipx.decode_name(e, "gbk") for e in entries]
        self.assertEqual(names[0], "档案-001-封面.txt")
        self.assertEqual(names[5], "重名页.txt")
        self.assertEqual(names[6], "重名页.txt")
        self.assertEqual(sum(e.uncompressed_size for e in entries), 96 * 1024 * 1024)
        methods = {e.method for e in entries}
        self.assertEqual(methods, {0, 8})
        self.assertTrue(all(not e.utf8_flagged for e in entries))
        zipx.verify_entries(GOOD_SAMPLE, entries, "gbk")  # 不抛异常即通过

    def test_corrupt_sample_crc_failure(self):
        entries = zipx.parse_zip(BAD_SAMPLE)
        with self.assertRaises(zipx.EntryErrorGroup) as ctx:
            zipx.verify_entries(BAD_SAMPLE, entries, "gbk")
        self.assertEqual(len(ctx.exception.failures), 1)
        fail = ctx.exception.failures[0]
        self.assertEqual(fail.entry_index, 0)
        self.assertIn("CRC", str(fail))

    def test_conversion_byte_identical_and_utf8(self):
        import zipfile
        entries = zipx.parse_zip(GOOD_SAMPLE)
        names = [zipx.decode_name(e, "gbk") for e in entries]
        names[6] = "重名页-第二份.txt"  # 解决重名
        out = self._p("out.zip")
        zipx.write_utf8_zip(GOOD_SAMPLE, entries, names, out)

        with zipfile.ZipFile(out) as z:
            bad = z.testzip()
            self.assertIsNone(bad)
            infos = z.infolist()
            self.assertEqual(len(infos), 12)
            for info in infos:
                self.assertTrue(info.flag_bits & 0x800, "输出 ZIP 页名必须带 UTF-8 标志")
                self.assertFalse(info.flag_bits & 0x0008, "输出不得使用数据描述符")
            self.assertEqual(z.namelist()[6], "重名页-第二份.txt")
            self.assertEqual(len(set(z.namelist())), 12)
            # 逐字节内容比对：zipfile 无法按索引读重名条目，改用自定义引擎按偏移比对
            with open(GOOD_SAMPLE, "rb") as srcf:
                for i, (entry, info) in enumerate(zip(entries, infos)):
                    srcf.seek(entry.data_offset)
                    raw = srcf.read(entry.compressed_size)
                    if entry.method == zipx.METHOD_STORED:
                        expected = raw
                    else:
                        expected = zlib.decompress(raw, -15)
                    got = z.read(info)
                    self.assertEqual(got, expected, f"第 {i + 1} 页内容不一致")
                    self.assertEqual(info.CRC, entry.crc32)
                    # 单页压缩后不超原条目与解压长度（可压的 Stored 页可转为 Deflate）
                    self.assertLessEqual(info.compress_size, entry.compressed_size)
                    self.assertLessEqual(info.compress_size, entry.uncompressed_size)
            # 总大小不超过 36 MiB；可压 Stored 页转成 Deflate，32 MiB 不可压页保持 Stored
            self.assertLessEqual(os.path.getsize(out), 36 * 1024 * 1024)
            self.assertEqual(infos[0].compress_type, zipx.METHOD_DEFLATED)
            self.assertEqual(infos[10].compress_type, zipx.METHOD_STORED)
            self.assertEqual(infos[10].file_size, 32 * 1024 * 1024)

    def test_local_headers_carry_sizes_without_descriptors(self):
        out = self._p("hdr.zip")
        entries = zipx.parse_zip(GOOD_SAMPLE)
        names = [f"p{i}.bin" for i in range(len(entries))]
        zipx.write_utf8_zip(GOOD_SAMPLE, entries, names, out)
        out_entries = zipx.parse_zip(out)
        with open(out, "rb") as f:
            for e in out_entries:
                f.seek(e.local_header_offset)
                hdr = struct.unpack("<4sHHHHHIIIHH", f.read(30))
                flags = hdr[2]
                self.assertFalse(flags & 0x0008, "本地头不得带数据描述符")
                self.assertEqual(hdr[6], e.crc32)
                self.assertEqual(hdr[7], e.compressed_size)
                self.assertEqual(hdr[8], e.uncompressed_size)

    def test_cp437_and_utf8_flagged_entries(self):
        p = self._p("mixed.zip")
        make_zip(p, [
            {"name": "ASCII.TXT".encode("cp437"), "data": b"hello", "method": 0},
            {"name": "中文页.txt".encode("utf-8"), "data": b"utf8-data",
             "method": 8, "flag": 0x0800},
        ])
        entries = zipx.parse_zip(p)
        self.assertFalse(entries[0].utf8_flagged)
        self.assertTrue(entries[1].utf8_flagged)
        self.assertEqual(zipx.decode_name(entries[0], "cp437"), "ASCII.TXT")
        self.assertEqual(zipx.decode_name(entries[1], "cp437"), "中文页.txt")
        # GBK 解码 ASCII 也成立
        self.assertEqual(zipx.decode_name(entries[0], "gbk"), "ASCII.TXT")

    def test_gbk_decode_failure_surfaces(self):
        p = self._p("badenc.zip")
        # 0xFF 0xFE 不是合法 GBK 序列，也不带 UTF-8 标志
        make_zip(p, [{"name": b"\xff\xfe.dat", "data": b"x", "method": 0}])
        entries = zipx.parse_zip(p)
        with self.assertRaises(UnicodeDecodeError):
            zipx.decode_name(entries[0], "gbk")

    def test_rejects_encrypted_entry(self):
        p = self._p("enc.zip")
        make_zip(p, [{"name": b"a.txt", "data": b"x", "method": 0, "flag": 0x0001}])
        with self.assertRaisesRegex(zipx.ZipError, "加密"):
            zipx.parse_zip(p)

    def test_rejects_subdirectory(self):
        p = self._p("dir.zip")
        make_zip(p, [{"name": b"sub/a.txt", "data": b"x", "method": 0}])
        with self.assertRaisesRegex(zipx.ZipError, "子目录"):
            zipx.parse_zip(p)
        p2 = self._p("dir2.zip")
        make_zip(p2, [{"name": b"folder/", "data": b"", "method": 0}])
        with self.assertRaisesRegex(zipx.ZipError, "子目录"):
            zipx.parse_zip(p2)

    def test_rejects_unsupported_method(self):
        # 手工写一个 method=9 (Deflate64) 的条目
        p = self._p("m9.zip")
        with open(p, "wb") as z:
            data = b"abc"
            name = b"a.txt"
            off = z.tell()
            z.write(struct.pack("<4sHHHHHIIIHH", LOCAL_SIG, 20, 0, 9, 0, 0x21,
                                0, len(data), len(data), len(name), 0))
            z.write(name + data)
            cd = z.tell()
            z.write(struct.pack("<4sHHHHHHIIIHHHHHII", CD_SIG, 20, 20, 0, 9, 0, 0x21,
                                0, len(data), len(data), len(name), 0, 0, 0, 0, 0, off))
            z.write(name)
            z.write(struct.pack("<4sHHHHIIH", EOCD_SIG, 0, 0, 1, 1, z.tell() - cd, cd, 0))
        with self.assertRaisesRegex(zipx.ZipError, "压缩方式"):
            zipx.parse_zip(p)

    def test_rejects_data_descriptor_flag(self):
        p = self._p("dd.zip")
        make_zip(p, [{"name": b"a.txt", "data": b"abc", "method": 8, "flag": 0x0008}])
        with self.assertRaisesRegex(zipx.ZipError, "描述符"):
            zipx.parse_zip(p)

    def test_bad_central_signature(self):
        p = self._p("badsig.zip")
        make_zip(p, [{"name": b"a.txt", "data": b"abc"}])
        with open(p, "r+b") as f:
            f.seek(0)
            self.assertEqual(f.read(4), LOCAL_SIG)
            # 找到中心目录签名并破坏
            blob = open(p, "rb").read()
            cd_pos = blob.find(CD_SIG)
            f.seek(cd_pos)
            f.write(b"XX\x01\x02")
        with self.assertRaisesRegex(zipx.ZipError, "签名损坏"):
            zipx.parse_zip(p)

    def test_missing_eocd(self):
        p = self._p("noeocd.zip")
        with open(p, "wb") as f:
            f.write(b"not a zip file at all" * 10)
        with self.assertRaisesRegex(zipx.ZipError, "EOCD|ZIP"):
            zipx.parse_zip(p)

    def test_truncated_archive(self):
        p = self._p("trunc.zip")
        make_zip(p, [{"name": b"a.txt", "data": b"hello world"}])
        # 截断整个 EOCD
        with open(p, "r+b") as f:
            f.truncate(os.path.getsize(p) - 10)
        with self.assertRaises(zipx.ZipError):
            zipx.parse_zip(p)

    def test_truncated_entry_data(self):
        p = self._p("truncdata.zip")
        make_zip(p, [{"name": b"a.txt", "data": b"hello world"}])
        # 截掉数据区最后 3 字节（中心目录仍保留 -> 本地头越界检查）
        size = os.path.getsize(p)
        with open(p, "rb") as f:
            blob = f.read()
        cd_pos = blob.find(CD_SIG)
        with open(p, "r+b") as f:
            f.truncate(cd_pos - 3)
        # 在文件尾部重新拼上中心目录+EOCD，使数据区真正变短
        with open(p, "ab") as f:
            f.write(blob[cd_pos:])
        with self.assertRaises(zipx.ZipError):
            zipx.parse_zip(p)

    def test_deflate_stream_corruption(self):
        # 损坏 Deflate 数据：在压缩字节中间翻转一个字节，触发解压错误或 CRC 不符
        p = self._p("deflatbad.zip")
        make_zip(p, [{"name": b"a.txt", "data": b"x" * 5000, "method": 8}])
        entries = zipx.parse_zip(p)
        data_off = entries[0].data_offset
        with open(p, "r+b") as f:
            f.seek(data_off + 5)
            b = f.read(1)
            f.seek(data_off + 5)
            f.write(bytes([b[0] ^ 0xFF]))
        entries = zipx.parse_zip(p)  # 结构仍然完好
        with self.assertRaises(zipx.EntryErrorGroup):
            zipx.verify_entries(p, entries, "gbk")

    def test_validate_new_name_rules(self):
        self.assertIsNone(zipx.validate_new_name("正常页.txt", 0))
        self.assertIn("空", zipx.validate_new_name("", 0))
        self.assertIn("路径", zipx.validate_new_name("a/b.txt", 1))
        self.assertIn("路径", zipx.validate_new_name("a\\b.txt", 1))
        self.assertIn("空字节", zipx.validate_new_name("a\x00b", 1))
        long_name = "页" * 30000
        self.assertIn("65535", zipx.validate_new_name(long_name, 0))

    # ---------------------------------------------------------- 坏包样本逐类

    def _bad(self, name):
        return os.path.join(BAD_DIR, name)

    def _assert_bad(self, name, needle):
        try:
            entries = zipx.parse_zip(self._bad(name))
            zipx.verify_entries(self._bad(name), entries, "gbk")
        except zipx.ZipError as exc:
            message = str(exc)
        except zipx.EntryErrorGroup as exc:
            message = "; ".join(str(x) for x in exc.failures)
        else:
            self.fail(f"{name} 应被拒绝但通过了校验")
        self.assertIn(needle, message, f"{name} 报错不够明确：{message}")

    def test_bad_magic_samples(self):
        self._assert_bad("bad_magic.zip", "本地文件头签名损坏")
        self._assert_bad("bad_magic_cd.zip", "中心目录包头签名损坏")

    def test_truncation_samples(self):
        self._assert_bad("truncated.zip", "EOCD")
        self._assert_bad("truncated_data.zip", "超出")

    def test_crc_samples(self):
        self._assert_bad("bad_crc_stored.zip", "CRC")
        self._assert_bad("bad_crc_deflate.zip", "Deflate")

    def test_local_vs_central_mismatch(self):
        self._assert_bad("bad_local_vs_cd.zip", "不一致")

    def test_overlap_entries(self):
        self._assert_bad("overlap_entries.zip", "重叠")

    def test_deflate_oversize_and_trailing(self):
        self._assert_bad("deflate_oversize.zip", "超过")
        self._assert_bad("deflate_trailing.zip", "尾随")

    def test_deflate_bomb_memory_bounded(self):
        # 声明解压 100 字节，实际流可解出数百 MB：必须及时报错且不膨胀内存
        import resource
        co = zlib.compressobj(9, zlib.DEFLATED, -15)
        comp = co.compress(b"\x00" * 50_000_000) + co.flush()
        p = self._p("bomb.zip")
        name = b"bomb.bin"
        with open(p, "wb") as f:
            crc = zlib.crc32(b"\x00" * 100) & 0xFFFFFFFF
            off = f.tell()
            f.write(struct.pack("<4sHHHHHIIIHH", LOCAL_SIG, 20, 0, 8, 0, 0x21,
                                crc, len(comp), 100, len(name), 0))
            f.write(name + comp)
            cd = f.tell()
            f.write(struct.pack("<4sHHHHHHIIIHHHHHII", CD_SIG, 0x0314, 20, 0, 8,
                                0, 0x21, crc, len(comp), 100, len(name),
                                0, 0, 0, 0, 0, off))
            f.write(name)
            f.write(struct.pack("<4sHHHHIIH", EOCD_SIG, 0, 0, 1, 1,
                                f.tell() - cd, cd, 0))
        before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        entries = zipx.parse_zip(p)
        with self.assertRaises(zipx.EntryErrorGroup):
            zipx.verify_entries(p, entries, "gbk")
        growth_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - before
        self.assertLess(growth_kb, 8 * 1024, f"解压炸弹导致内存增长 {growth_kb} KiB")


class MultipartTests(unittest.TestCase):
    def test_basic_fields_and_file_spill(self):
        boundary = "----testboundary123"
        body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="encoding"\r\n\r\n'
            "gbk\r\n"
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="zipfile"; filename="x.zip"\r\n'
            "Content-Type: application/zip\r\n\r\n"
        ).encode() + b"PK\x03\x04binarydata" * 1000 + f"\r\n--{boundary}--\r\n".encode()

        class FakeInput:
            def __init__(self, data):
                self.buf = io.BytesIO(data)

            def read(self, n):
                return self.buf.read(n)

        environ = {
            "CONTENT_TYPE": f"multipart/form-data; boundary={boundary}",
            "CONTENT_LENGTH": str(len(body)),
            "wsgi.input": FakeInput(body),
        }
        tmp = tempfile.mkdtemp(prefix="mp-test-")
        try:
            fields, files = parse_multipart(environ, tmp)
            self.assertEqual(fields["encoding"], "gbk")
            path, fname = files["zipfile"]
            self.assertEqual(fname, "x.zip")
            with open(path, "rb") as f:
                self.assertEqual(f.read(), b"PK\x03\x04binarydata" * 1000)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_missing_boundary_rejected(self):
        environ = {"CONTENT_TYPE": "multipart/form-data", "CONTENT_LENGTH": "10",
                   "wsgi.input": io.BytesIO(b"x" * 10)}
        with self.assertRaises(MultipartError):
            parse_multipart(environ, tempfile.mkdtemp())

    def test_truncated_body_rejected(self):
        boundary = "b"
        body = f"--{boundary}\r\nContent-Disposition: form-data; name=\"f\"\r\n\r\nabc".encode()
        environ = {
            "CONTENT_TYPE": f"multipart/form-data; boundary={boundary}",
            "CONTENT_LENGTH": str(len(body)),
            "wsgi.input": io.BytesIO(body),
        }
        with self.assertRaises(MultipartError):
            parse_multipart(environ, tempfile.mkdtemp())


class WsgiFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wsgi-test-")
        self.app = Application(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _request(self, method, path, body=b"", content_type=None):
        captured = {}

        def start_response(status, headers):
            captured["status"] = status
            captured["headers"] = dict(headers)

        environ = {
            "REQUEST_METHOD": method,
            "PATH_INFO": path,
            "QUERY_STRING": "",
            "CONTENT_LENGTH": str(len(body)),
            "CONTENT_TYPE": content_type or "",
            "wsgi.input": io.BytesIO(body),
        }
        result = self.app(environ, start_response)
        data = b"".join(result)
        if hasattr(result, "close"):
            result.close()
        return captured["status"], captured["headers"], data

    @staticmethod
    def _multipart(field_name, filename, payload, encoding="gbk"):
        boundary = "----wsgi-boundary"
        parts = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="encoding"\r\n\r\n'
            f"{encoding}\r\n"
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{field_name}"; '
            f'filename="{filename}"\r\n'
            "Content-Type: application/zip\r\n\r\n"
        ).encode() + payload + f"\r\n--{boundary}--\r\n".encode()
        return parts, f"multipart/form-data; boundary={boundary}"

    def test_index_and_health(self):
        status, _, body = self._request("GET", "/")
        self.assertEqual(status, "200 OK")
        self.assertIn("旧光盘".encode(), body)
        status, _, body = self._request("GET", "/health")
        self.assertEqual(status, "200 OK")
        self.assertEqual(body, b"ok\n")

    def test_full_flow_good_zip_rename_and_download(self):
        # 小型双页重名 ZIP
        src = os.path.join(self.tmp, "src.zip")
        make_zip(src, [
            {"name": "重名页.txt".encode("gbk"), "data": b"content-A" * 100, "method": 8},
            {"name": "重名页.txt".encode("gbk"), "data": b"content-B-different", "method": 0},
        ])
        payload = open(src, "rb").read()
        body, ctype = self._multipart("zipfile", "old.zip", payload)
        status, headers, page = self._request("POST", "/analyze", body, ctype)
        self.assertEqual(status, "200 OK", page[:500])
        self.assertIn("同名页".encode(), page)
        # 提取会话 id
        import re
        m = re.search(rb'name="id" value="([0-9a-f]{32})"', page)
        self.assertIsNotNone(m)
        sid = m.group(1).decode()
        names = re.findall(rb'name="name_(\d+)" value="([^"]+)"', page)
        self.assertEqual(len(names), 2)

        form = (f"id={sid}&encoding=gbk&action=convert&name_0=重名页.txt&"
                "name_1=重名页-副本.txt").encode()
        status, headers, out = self._request(
            "POST", "/convert", form, "application/x-www-form-urlencoded")
        self.assertEqual(status, "200 OK", out[:300])
        self.assertEqual(headers["Content-Type"], "application/zip")
        out_path = os.path.join(self.tmp, "downloaded.zip")
        with open(out_path, "wb") as f:
            f.write(out)

        import zipfile
        with zipfile.ZipFile(out_path) as z:
            self.assertEqual(len(z.namelist()), 2)
            self.assertEqual(z.namelist(), ["重名页.txt", "重名页-副本.txt"])
            self.assertEqual(z.read(z.namelist()[0]), b"content-A" * 100)
            self.assertEqual(z.read(z.namelist()[1]), b"content-B-different")
            self.assertTrue(all(i.flag_bits & 0x800 for i in z.infolist()))

    def test_duplicate_names_block_download(self):
        src = os.path.join(self.tmp, "src.zip")
        make_zip(src, [
            {"name": "同名.txt".encode("gbk"), "data": b"a"},
            {"name": "同名.txt".encode("gbk"), "data": b"b"},
        ])
        body, ctype = self._multipart("zipfile", "old.zip", open(src, "rb").read())
        _, _, page = self._request("POST", "/analyze", body, ctype)
        import re
        sid = re.search(rb'name="id" value="([0-9a-f]{32})"', page).group(1).decode()
        form = (f"id={sid}&encoding=gbk&action=convert&name_0=同名.txt&name_1=同名.txt").encode()
        status, _, page2 = self._request(
            "POST", "/convert", form, "application/x-www-form-urlencoded")
        self.assertEqual(status, "200 OK")
        self.assertIn("重复".encode(), page2)

    def test_corrupt_upload_no_product(self):
        # 使用小损坏包即可（不依赖 96 MiB 样包）
        src = os.path.join(self.tmp, "bad.zip")
        make_zip(src, [{"name": "a.txt".encode("gbk"), "data": b"abcdef"}],
                 corrupt_local=True)
        body, ctype = self._multipart("zipfile", "bad.zip", open(src, "rb").read())
        status, _, page = self._request("POST", "/analyze", body, ctype)
        self.assertEqual(status, "400 Bad Request")
        self.assertIn("CRC".encode(), page)
        self.assertIn("不会产出".encode(), page)
        # 没有任何 converted.zip 残留
        leftover = []
        for dirpath, _dirs, files in os.walk(self.tmp):
            leftover += [f for f in files if f == "converted.zip"]
        self.assertEqual(leftover, [])

    def test_bad_headers_rejected_with_reason(self):
        # 合法 multipart 包裹非法 ZIP 内容，应进入 ZIP 层并报 EOCD 错误
        body, ctype = self._multipart("zipfile", "junk.zip", b"this is not a zip" * 5)
        status, _, page = self._request("POST", "/analyze", body, ctype)
        self.assertEqual(status, "400 Bad Request")
        self.assertIn("EOCD".encode(), page)

    def test_encoding_switch_gbk_to_cp437(self):
        src = os.path.join(self.tmp, "enc.zip")
        make_zip(src, [{"name": b"ASCII.DAT", "data": b"1234"}])
        body, ctype = self._multipart("zipfile", "enc.zip", open(src, "rb").read(),
                                      encoding="gbk")
        _, _, page = self._request("POST", "/analyze", body, ctype)
        import re
        sid = re.search(rb'name="id" value="([0-9a-f]{32})"', page).group(1).decode()
        form = f"id={sid}&encoding=cp437&action=reencode&name_0=ASCII.DAT".encode()
        status, _, page2 = self._request(
            "POST", "/convert", form, "application/x-www-form-urlencoded")
        self.assertEqual(status, "200 OK")
        self.assertIn("CP437".encode(), page2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
