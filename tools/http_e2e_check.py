#!/usr/bin/env python3
"""真实 HTTP 端到端验证 + 服务进程峰值 RSS 测量。

流程：
1. 启动 wsgiref 单线程服务（与容器内 waitress 同为流式处理，内存特征一致）；
2. 上传 96 MiB 正常样包（multipart 手工分块拼装，不整体读入内存）；
3. 解决重名后下载新 ZIP，校验 UTF-8 标志、条目数与逐字节内容一致；
4. 上传末页损坏副本，确认页面说明 CRC 原因且无成品；
5. 全程轮询 /proc/<pid>/status 的 VmHWM，输出峰值 RSS 并断言 <= 64 MiB。

仅使用标准库。用法：python3 tools/http_e2e_check.py
"""

from __future__ import annotations

import io
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from app import zipx  # noqa: E402

GOOD = os.path.join(ROOT, "samples", "sample_gbk_96MiB.zip")
BAD = os.path.join(ROOT, "samples", "sample_gbk_96MiB_corrupt.zip")
PORT = int(os.environ.get("TEST_PORT", "18080"))
BASE = f"http://127.0.0.1:{PORT}"
LIMIT_BYTES = 64 * 1024 * 1024
BOUNDARY = "----e2eboundary"


def read_peak_rss(pid: int) -> int:
    try:
        with open(f"/proc/{pid}/status", "r", encoding="ascii") as f:
            for line in f:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1]) * 1024  # kB -> bytes
    except OSError:
        return 0
    return 0


class MultipartStream(io.RawIOBase):
    """把表单头部 + 文件分块 + 尾部拼成流式请求体。"""

    def __init__(self, file_path: str, encoding: str):
        self._parts: list[bytes] = []
        self._fh = open(file_path, "rb")
        head = (
            f"--{BOUNDARY}\r\n"
            'Content-Disposition: form-data; name="encoding"\r\n\r\n'
            f"{encoding}\r\n"
            f"--{BOUNDARY}\r\n"
            'Content-Disposition: form-data; name="zipfile"; '
            f'filename="{os.path.basename(file_path)}"\r\n'
            "Content-Type: application/zip\r\n\r\n"
        ).encode()
        self._parts.append(head)
        self._tail = f"\r\n--{BOUNDARY}--\r\n".encode()
        self._tail_sent = False
        self._size = len(head) + os.path.getsize(file_path) + len(self._tail)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:  # type: ignore[override]
        n = len(buffer)
        if self._parts:
            chunk = self._parts.pop(0)
            take = min(n, len(chunk))
            buffer[:take] = chunk[:take]
            if take < len(chunk):
                self._parts.insert(0, chunk[take:])
            return take
        if self._tail_sent:
            if not self._fh.closed:
                self._fh.close()
            return 0
        chunk = self._fh.read(n)
        if chunk:
            buffer[: len(chunk)] = chunk
            return len(chunk)
        take = min(n, len(self._tail))
        buffer[:take] = self._tail[:take]
        self._tail = self._tail[take:]
        if not self._tail:
            self._tail_sent = True
            self._fh.close()
        return take

    def __len__(self) -> int:
        return self._size


def http_post_file(path: str, file_path: str, encoding: str = "gbk"):
    stream = MultipartStream(file_path, encoding)
    req = urllib.request.Request(
        BASE + path,
        data=stream,
        method="POST",
        headers={
            "Content-Type": f"multipart/form-data; boundary={BOUNDARY}",
            "Content-Length": str(len(stream)),
            "Transfer-Encoding": "identity",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as exc:
        # 损坏包等场景服务端以 4xx 返回说明页，属预期响应
        return exc.code, exc.headers, exc.read()


def http_post_form(path: str, form: bytes):
    req = urllib.request.Request(
        BASE + path,
        data=form,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Content-Length": str(len(form))},
    )
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read()


def http_get(path: str):
    with urllib.request.urlopen(BASE + path, timeout=60) as resp:
        return resp.status, resp.headers, resp.read()


def wait_ready(pid: int, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            http_get("/health")
            return
        except OSError:
            time.sleep(0.2)
    raise RuntimeError("服务未在规定时间内就绪")


def main() -> int:
    workdir = tempfile.mkdtemp(prefix="e2e-data-")
    env = dict(os.environ)
    env["PYTHONPATH"] = ROOT
    env["APP_DATA_DIR"] = workdir
    env["APP_PORT"] = str(PORT)
    env["PYTHONUNBUFFERED"] = "1"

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

        # ---------- 1. 正常样包：上传 ----------
        print("[e2e] 上传正常样包（96 MiB 展开）…")
        status, _, page = http_post_file("/analyze", GOOD)
        assert status == 200, f"analyze 状态码 {status}"
        assert "同名页".encode() in page, "页面应标注同名页"
        sid = re.search(rb'name="id" value="([0-9a-f]{32})"', page).group(1).decode()
        names = re.findall(rb'name="name_(\d+)" value="([^"]+)"', page)
        assert len(names) == 12, f"应有 12 个页名输入框，实际 {len(names)}"
        print(f"[e2e] 会话 {sid[:12]}… 建立，页面列出 12 页并标出重名")

        # ---------- 2. 不改名直接提交，应被拦下 ----------
        import urllib.parse  # noqa: E402
        pairs = [("id", sid), ("encoding", "gbk"), ("action", "convert")]
        pairs += [(f"name_{i}", n.decode()) for i, n in names]
        form = urllib.parse.urlencode(pairs).encode()
        status, _, blocked = http_post_form("/convert", form)
        assert status == 200 and "重复".encode() in blocked, "重名未被拦截"
        print("[e2e] 重名状态下下载被正确拦截")

        # ---------- 3. 改名后下载 ----------
        fixed = {("name_" + i.decode()): n.decode() for i, n in names}
        fixed["name_6"] = "重名页-第二份.txt"
        pairs = [("id", sid), ("encoding", "gbk"), ("action", "convert")]
        pairs += [(f"name_{i}", fixed[f"name_{i}"]) for i in range(len(names))]
        form = urllib.parse.urlencode(pairs).encode()
        status, headers, blob = http_post_form("/convert", form)
        assert status == 200, f"convert 状态码 {status}，响应：{blob[:300]!r}"
        ctype = headers.get_content_type()
        assert ctype == "application/zip", f"内容类型 {ctype}，响应：{blob[:300]!r}"
        out_path = os.path.join(workdir, "downloaded.zip")
        with open(out_path, "wb") as f:
            f.write(blob)
        print(f"[e2e] 下载新 ZIP：{len(blob):,} 字节")

        # ---------- 4. 校验新 ZIP ----------
        src_entries = zipx.parse_zip(GOOD)
        with zipfile.ZipFile(out_path) as z:
            assert z.testzip() is None, "新 ZIP 的 CRC 校验失败"
            infos = z.infolist()
            assert len(infos) == 12
            assert all(i.flag_bits & 0x800 for i in infos), "页名未全部带 UTF-8 标志"
            assert len(set(z.namelist())) == 12, "页名仍不唯一"
            with open(GOOD, "rb") as srcf:
                for i, (entry, info) in enumerate(zip(src_entries, infos)):
                    srcf.seek(entry.data_offset)
                    raw = srcf.read(entry.compressed_size)
                    expected = raw if entry.method == 0 else zlib.decompress(raw, -15)
                    assert z.read(info) == expected, f"第 {i + 1} 页内容不一致"
                    assert info.CRC == entry.crc32, f"第 {i + 1} 页 CRC 变化"
        print("[e2e] 新 ZIP：12 页全部 UTF-8 标记、页名唯一、逐字节内容与 CRC 一致")

        # ---------- 5. 损坏样包：必须报错且无成品 ----------
        print("[e2e] 上传末页损坏副本…")
        status, _, err_page = http_post_file("/analyze", BAD)
        assert status == 400, f"损坏包应返回 400，实际 {status}"
        assert "CRC".encode() in err_page, "页面应说明 CRC 不符原因"
        assert "末页".encode() in err_page or "第 12 页".encode() in err_page, "应指出损坏页"
        assert "不会产出".encode() in err_page
        leftovers = []
        for dirpath, _d, files in os.walk(workdir):
            leftovers += [f for f in files if f == "converted.zip"]
        assert not leftovers, "损坏请求后残留成品文件"
        print("[e2e] 损坏包被拒绝，页面说明 CRC 不符，无成品残留")

    except AssertionError as exc:
        import traceback
        traceback.print_exc()
        failures.append(str(exc) or "(assertion without message)")
    finally:
        # 采集峰值（VmHWM 为进程生命周期峰值，不依赖采样时机）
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
