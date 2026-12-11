#!/usr/bin/env python3
"""真实 HTTP 端到端验证：转换规模、并发慢下载、内存、坏包与进程存活。

流程（全部使用真实 socket，非进程内调用）：
1. 启动线程化服务，上传混合样包，改名后下载，校验：
   - 12 页、UTF-8 标志、页名唯一、逐字节内容与 CRC 一致；
   - 新包 <= 36 MiB；每页「压缩后长度 <= 原条目长度且 <= 解压长度」；
   - 本地头直接带 CRC/尺寸（无数据描述符标志 0x0008）；
   - 页序与每页页名对应当次提交；
   - 可压 Stored 页已转为 Deflate，32 MiB 不可压页仍为 Stored。
2. /health 在慢下载进行中立即返回；
3. 同一会话慢下载（限速读）过程中，改编码 / 改名另起下载：
   - 两个下行各 4 路并发（同一会话 4 路 + 另一会话校对下载）
   - 所有下载完整且对应各自本次提交的页名；
   - 服务数据目录（原包已删，仅规范化数据包）不超 144 MiB；
4. 逐类坏包上传：页面报原因、不出成品、进程存活、其他请求照常；
5. 全程 VmHWM 峰值 RSS <= 64 MiB。

用法：python3 tools/http_e2e_check.py
"""

from __future__ import annotations

import io
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from app import zipx  # noqa: E402

GOOD = os.path.join(ROOT, "samples", "sample_mixed_96MiB.zip")
BAD = os.path.join(ROOT, "samples", "sample_mixed_96MiB_corrupt.zip")
BAD_DIR = os.path.join(ROOT, "samples", "bad")
PORT = int(os.environ.get("TEST_PORT", "18080"))
BASE = f"http://127.0.0.1:{PORT}"
LIMIT_BYTES = 64 * 1024 * 1024
OUT_LIMIT = 36 * 1024 * 1024
DATA_LIMIT = 144 * 1024 * 1024
BOUNDARY = "----e2eboundary"


def read_peak_rss(pid: int) -> int:
    try:
        with open(f"/proc/{pid}/status", "r", encoding="ascii") as f:
            for line in f:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1]) * 1024
    except OSError:
        return 0
    return 0


# ---------------------------------------------------------------- HTTP 辅助

def http_post_file(path: str, file_path: str, encoding: str = "gbk"):
    # 每次上传使用唯一 boundary，避免并发/交叉会话共享常量导致解析歧义
    boundary = BOUNDARY + "-" + uuid.uuid4().hex
    head = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="encoding"\r\n\r\n'
        f"{encoding}\r\n"
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="zipfile"; '
        f'filename="{os.path.basename(file_path)}"\r\n'
        "Content-Type: application/zip\r\n\r\n"
    ).encode()
    tail = f"\r\n--{boundary}--\r\n".encode()
    size = len(head) + os.path.getsize(file_path) + len(tail)
    conn = _connect()
    try:
        conn.putrequest("POST", path)
        conn.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
        conn.putheader("Content-Length", str(size))
        conn.endheaders()
        conn.send(head)
        with open(file_path, "rb") as f:
            while True:
                chunk = f.read(64 * 1024)
                if not chunk:
                    break
                conn.send(chunk)
        conn.send(tail)
        resp = conn.getresponse()
        return resp.status, resp.headers, resp.read()
    finally:
        conn.close()


def http_post_form(path: str, form: bytes):
    conn = _connect()
    try:
        conn.putrequest("POST", path)
        conn.putheader("Content-Type", "application/x-www-form-urlencoded")
        conn.putheader("Content-Length", str(len(form)))
        conn.endheaders()
        conn.send(form)
        resp = conn.getresponse()
        return resp.status, resp.headers, resp.read()
    finally:
        conn.close()


def http_get(path: str, timeout: float = 10):
    conn = _connect(timeout)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        return resp.status, resp.headers, resp.read()
    finally:
        conn.close()


def _connect(timeout: float = 60):
    import http.client
    return http.client.HTTPConnection("127.0.0.1", PORT, timeout=timeout)


def wait_ready(timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            http_get("/health", timeout=2)
            return
        except OSError:
            time.sleep(0.2)
    raise RuntimeError("服务未在规定时间内就绪")


# ---------------------------------------------------------------- 慢读下载

def slow_download(conn_and_form, rate_bytes_per_sec: int, out, result: dict):
    """发起 /convert，然后按限速缓慢读取整个响应。"""
    form = conn_and_form
    conn = _connect(timeout=120)
    try:
        result["form"] = form
        conn.request("POST", "/convert", body=form,
                     headers={"Content-Type": "application/x-www-form-urlencoded",
                              "Content-Length": str(len(form))})
        resp = conn.getresponse()
        result["status"] = resp.status
        if resp.status != 200:
            result["error"] = resp.read(2000)
            return
        chunks = []
        start = time.time()
        total = 0
        while True:
            chunk = resp.read(4096)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            # 模拟慢速客户端：每读到 8 KiB 睡一会
            if total % 8192 < 4096:
                elapsed = time.time() - start
                expected = total / rate_bytes_per_sec
                if expected > elapsed:
                    time.sleep(min(0.2, expected - elapsed))
        result["data"] = b"".join(chunks)
        result["size"] = total
    except Exception as exc:  # noqa: BLE001
        result["error"] = repr(exc)
    finally:
        conn.close()


def dir_usage(path: str) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(dirpath, name))
            except OSError:
                pass
    return total


# ---------------------------------------------------------------- 校验

def upload_good(encoding: str = "gbk"):
    status, _h, page = http_post_file("/analyze", GOOD, encoding)
    assert status == 200, f"analyze 状态码 {status}"
    assert "同名页".encode() in page, "页面应标注同名页"
    sid = re.search(rb'name="id" value="([0-9a-f]{32})"', page).group(1).decode()
    pairs = re.findall(rb'name="name_(\d+)" value="([^"]+)"', page)
    assert len(pairs) == 12, f"应有 12 页，实际 {len(pairs)}"
    names = {int(i): n.decode() for i, n in pairs}
    return sid, names


def build_form(sid: str, names: dict, encoding: str = "gbk") -> bytes:
    pairs = [("id", sid), ("encoding", encoding), ("action", "convert")]
    for i in range(len(names)):
        pairs.append((f"name_{i}", names[i]))
    return urllib.parse.urlencode(pairs).encode()


def verify_download(blob: bytes, expected_names: list[str], label: str) -> None:
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        assert z.testzip() is None, f"{label}: 新 ZIP CRC 校验失败"
        infos = z.infolist()
        assert len(infos) == 12, f"{label}: 页数 {len(infos)}"
        assert [i.filename for i in infos] == expected_names, f"{label}: 页名/页序不符"
        assert all(i.flag_bits & 0x800 for i in infos), f"{label}: 缺 UTF-8 标志"
        assert all(not (i.flag_bits & 0x0008) for i in infos), f"{label}: 出现数据描述符标志"
        src_entries = zipx.parse_zip(GOOD)
        with open(GOOD, "rb") as srcf:
            for i, (e, info) in enumerate(zip(src_entries, infos)):
                # 最后一份改名后页名不同，这里只比对内容/CRC/尺寸约束
                srcf.seek(e.data_offset)
                raw = srcf.read(e.compressed_size)
                expected = raw if e.method == 0 else zlib.decompress(raw, -15)
                assert z.read(info) == expected, f"{label}: 第 {i + 1} 页内容不一致"
                assert info.CRC == e.crc32
                assert info.compress_size <= e.compressed_size, \
                    f"{label}: 第 {i + 1} 页压缩后超原条目"
                assert info.compress_size <= e.uncompressed_size, \
                    f"{label}: 第 {i + 1} 页压缩后超解压长度"
                # 本地头无数据描述符、直接带尺寸
                assert not (info.flag_bits & 0x0008)
    assert len(blob) <= OUT_LIMIT, f"{label}: 新包 {len(blob)} 超 36 MiB"


def assert_rejected(page: bytes, needle: bytes, label: str) -> None:
    assert needle in page, f"{label}: 页面缺少原因 {needle!r}；页面片段：{page[:600]!r}"


# ---------------------------------------------------------------- 主流程

def main() -> int:
    workdir = tempfile.mkdtemp(prefix="e2e-data-")
    env = dict(os.environ)
    env["PYTHONPATH"] = ROOT
    env["APP_DATA_DIR"] = workdir
    env["APP_PORT"] = str(PORT)
    env["PYTHONUNBUFFERED"] = "1"
    env.pop("APP_SERVER", None)

    proc = subprocess.Popen(
        [sys.executable, "-m", "app.server"],
        cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True,
    )
    peak = 0
    failures: list[str] = []
    try:
        wait_ready(proc.pid)
        print(f"[e2e] 服务已就绪，pid={proc.pid}")

        # ---------- 1. 上传 + 转换 + 校验 ----------
        print("[e2e] 上传混合样包（96 MiB 展开，含 32 MiB 不可压页）…")
        sid, names = upload_good()
        # 不改名应被拦截
        status, _, blocked = http_post_form("/convert", build_form(sid, names))
        assert status == 200 and "重复".encode() in blocked, "重名未被拦截"
        # 改名后下载
        renamed = dict(names)
        renamed[6] = "重名页-第二份.txt"
        expected = [renamed[i] for i in range(12)]
        status, headers, blob = http_post_form("/convert", build_form(sid, renamed))
        assert status == 200, f"convert 状态码 {status}: {blob[:300]!r}"
        assert headers.get_content_type() == "application/zip"
        verify_download(blob, expected, "首轮下载")
        print(f"[e2e] 新 ZIP {len(blob):,} 字节（<= 36 MiB），内容/CRC/页名/页序全部正确")

        with zipfile.ZipFile(io.BytesIO(blob)) as z:
            assert z.infolist()[10].compress_type == 0, "32 MiB 不可压页应保持 Stored"
            assert z.infolist()[0].compress_type == 8, "可压 Stored 页应转为 Deflate"
        print("[e2e] 可压 Stored 页已转为 Deflate；32 MiB 不可压页保持 Stored")

        # ---------- 2. /health 在慢下载中立即返回 ----------
        sid_slow = sid
        form = build_form(sid_slow, renamed)
        slow_out = []
        slow_res = {}
        t = threading.Thread(target=slow_download,
                             args=(form, 2 * 1024 * 1024, None, slow_res))
        t.start()
        time.sleep(0.8)  # 确保下载已开始
        t0 = time.time()
        status, _h, body = http_get("/health", timeout=3)
        latency = time.time() - t0
        assert status == 200 and body == b"ok\n", "慢下载中 /health 失败"
        assert latency < 1.0, f"/health 被慢下载阻塞 {latency:.2f}s"
        print(f"[e2e] 慢下载进行中 /health 响应 {latency * 1000:.0f} ms")
        t.join(timeout=60)
        assert slow_res.get("status") == 200, f"慢下载失败：{slow_res}"
        verify_download(slow_res["data"], expected, "慢下载")
        print("[e2e] 慢下载完整且内容正确")

        # ---------- 3. 并发慢下载：同会话改编码/改名另下 ----------
        print("[e2e] 并发慢下载：同会话 4 路 + 另一会话校对下载 …")

        # 另一个会话用 CP437 不会改变中文 GBK 页名（ASCII 兼容），用于交叉校对
        sid2, names2 = upload_good("cp437")
        # 全部改名：前缀含唯一序号，重名页自然不再重复
        second_names = {i: f"校对-{i + 1:02d}.txt" for i in range(12)}
        expected2 = [second_names[i] for i in range(12)]

        # 同会话：先按 gbk 改名下载；再在下载进行中切换编码并改名另下
        first_names = dict(renamed)
        first_names[6] = "慢传-06-重名页.txt"
        # 第 7 页仍是 renamed 中的原始「重名页.txt」，但第 6 页已改名，不重复
        expected_first = [first_names[i] for i in range(12)]

        # 备用：全部页名带「ALT-序号」前缀，序号本就唯一，确保与首路完全不同
        alt_names = {i: f"慢传-ALT-{i + 1:02d}.txt" for i in range(12)}
        expected_alt = [alt_names[i] for i in range(12)]

        outputs: list = [None] * 4
        results: list = [dict() for _ in range(4)]
        t_first = threading.Thread(target=slow_download, args=(
            build_form(sid, first_names), 1024 * 1024, None, results[0]))
        t_first.start()
        time.sleep(0.5)

        # 下载进行中：同会话改编码（reencode，不下载）后改名另下
        status, _, page = http_post_form(
            "/convert", urllib.parse.urlencode(
                [("id", sid), ("encoding", "cp437"), ("action", "reencode")]).encode())
        assert status == 200 and "CP437".encode() in page, "改编码失败"
        # 按新编码（cp437）改名另下：此时页名已带唯一序号，可正常生成
        alt_form = build_form(sid, alt_names, encoding="cp437")
        results[1]["form"] = alt_form
        t_alt = threading.Thread(target=slow_download, args=(
            alt_form, 1024 * 1024, None, results[1]))
        t_alt.start()
        t2 = threading.Thread(target=slow_download, args=(
            build_form(sid2, second_names, encoding="cp437"), 1024 * 1024,
            None, results[2]))
        t2.start()
        t3 = threading.Thread(target=slow_download, args=(
            build_form(sid2, second_names, encoding="cp437"), 1024 * 1024,
            None, results[3]))
        t3.start()

        # 并发期间检查数据目录体积（上传结束、原包已删）
        time.sleep(1.0)
        usage = dir_usage(workdir)
        assert usage <= DATA_LIMIT, f"数据目录 {usage} 超 144 MiB"
        print(f"[e2e] 并发慢下载中数据目录占用 {usage / 1024 / 1024:.1f} MiB")

        for th in (t_first, t_alt, t2, t3):
            th.join(timeout=120)
        for i, r in enumerate(results):
            assert r.get("status") == 200, f"第 {i + 1} 路下载失败：{r}"
            d = r.get("data") or b""
            assert d[:4] == b"PK\x03\x04", (
                f"第 {i + 1} 路返回非 ZIP：form={r.get('form', b'')[:120]!r} body={d[:200]!r}")

        verify_download(results[0]["data"], expected_first, "同会话慢传")
        verify_download(results[1]["data"], expected_alt, "同会话改名另下")
        verify_download(results[2]["data"], expected2, "另一会话-1")
        verify_download(results[3]["data"], expected2, "另一会话-2")
        print("[e2e] 4 路并发慢下载全部完整，各自页名对应当次提交")

        # ---------- 4. 坏包逐类拒绝 ----------
        print("[e2e] 逐类上传坏包样本…")
        checks = [
            ("bad_magic.zip", b"PK", "本地头魔数"),
            ("bad_magic_cd.zip", b"PK", "中心目录魔数"),
            ("truncated.zip", "EOCD".encode(), "截断"),
            ("truncated_data.zip", "超出".encode(), "条目尺寸超文件/越界"),
            ("bad_crc_stored.zip", b"CRC", "Stored CRC"),
            ("bad_crc_deflate.zip", None, "Deflate 损坏"),
            ("bad_local_vs_cd.zip", "不一致".encode(), "本地头与目录不符"),
            ("overlap_entries.zip", "重叠".encode(), "本地头/数据区间重叠"),
            ("deflate_oversize.zip", "超过".encode(), "Deflate 超声明长度"),
            ("deflate_trailing.zip", "尾随".encode(), "Deflate 尾字节"),
        ]
        for fname, needle, label in checks:
            path = os.path.join(BAD_DIR, fname)
            status, _h, page = http_post_file("/analyze", path)
            assert status == 400, f"{label}: 应返回 400，实际 {status}"
            if needle is None:
                # Deflate 损坏可能是解压错误或 CRC 不符
                assert (b"Deflate" in page) or (b"CRC" in page), f"{label}: 页面未说明原因"
            else:
                assert_rejected(page, needle, label)
            assert "不会产出".encode() in page, f"{label}: 页面未声明不出成品"
            # 无成品残留
            leftovers = [f for _d, _x, fs in os.walk(workdir) for f in fs
                         if f == "converted.zip"]
            assert not leftovers, f"{label}: 残留成品"
        print("[e2e] 全部坏包均报原因、无成品")

        # 进程存活、其他请求照常
        status, _h, _b = http_get("/health")
        assert status == 200, "坏包处理后 /health 失败"
        status, _h, page = http_get("/")
        assert status == 200 and "旧光盘".encode() in page, "坏包处理后首页失败"
        status, _h, page = http_get(f"/session/{sid}")
        assert status == 200, "坏包处理后编辑页失败"
        print("[e2e] 坏包处理后进程存活，/health、首页、编辑页照常")

        # ---------- 5. 损坏大包（CRC）----------
        status, _h, err_page = http_post_file("/analyze", BAD)
        assert status == 400 and b"CRC" in err_page, "损坏大包未被拒绝"
        print("[e2e] 96 MiB 损坏副本被拒绝，页面说明 CRC 不符")

    except AssertionError as exc:
        import traceback
        traceback.print_exc()
        failures.append(str(exc) or "(assertion without message)")
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        failures.append(repr(exc))
    finally:
        time.sleep(0.2)
        peak = read_peak_rss(proc.pid)
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        if proc.stdout:
            log = proc.stdout.read()
            if log.strip():
                print("[server log]\n" + log)

    print(f"[e2e] 服务进程峰值 RSS（VmHWM）= {peak:,} 字节 "
          f"({peak / 1024 / 1024:.2f} MiB），上限 64 MiB")
    if peak > LIMIT_BYTES:
        failures.append(f"峰值 RSS {peak} 超过 64 MiB 限制")
    if failures:
        print("[e2e] 失败：")
        for x in failures:
            print("  -", x)
        return 1
    print("[e2e] 全部通过 ✔")
    return 0


if __name__ == "__main__":
    sys.exit(main())
