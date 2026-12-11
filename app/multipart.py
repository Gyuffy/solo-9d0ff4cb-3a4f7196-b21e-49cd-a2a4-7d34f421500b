"""流式 multipart/form-data 解析器（纯标准库）。

只实现本服务需要的子集：普通文本字段 + 单个文件字段。
文件内容直接写入临时文件，内存中仅保留小字段与 64 KiB 分块，
保证 96 MiB 上传不会推高进程 RSS。

核心是一个带“边界前缀保留”的扫描器：每次从 wsgi.input 拉取一块，
在累积缓冲中查找 marker；找不到时只保留最后 len(marker)-1 字节，
其余作为数据输出，保证 marker 跨块时也能被识别。EOF 状态严格传播，
不会出现空转死循环。
"""

from __future__ import annotations

import os
import re
import tempfile

_CHUNK = 64 * 1024
_MAX_TEXT_BYTES = 4 * 1024
_DASHES = b"--"
_CRLF = b"\r\n"


class MultipartError(Exception):
    """请求体不是合法的 multipart/form-data。"""


def _parse_header_block(raw: bytes) -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    for line in raw.split(_CRLF):
        if not line or b":" not in line:
            continue
        name, value = line.split(b":", 1)
        params: dict[str, str] = {}
        pieces = value.decode("latin-1").split(";")
        main = pieces[0].strip().lower()
        for item in pieces[1:]:
            if "=" not in item:
                continue
            k, v = item.split("=", 1)
            v = v.strip()
            if len(v) >= 2 and v[0] == '"' and v[-1] == '"':
                v = v[1:-1]
            params[k.strip().lower()] = v
        result[name.decode("latin-1").strip().lower()] = {"_main": main, **params}
    return result


class _Scanner:
    """在 wsgi.input 之上做 marker 扫描，marker 始终保留在缓冲头部。

    remaining 跟踪 Content-Length 剩余字节数：达到声明长度后，
    即使底层流在 keep-alive 连接上会阻塞，也不再发起读取。
    """

    def __init__(self, stream, remaining: int):
        self._stream = stream
        self._buf = b""
        self._eof = False
        self._remaining = remaining

    def _pull(self) -> bool:
        """拉一块数据；返回是否取得了新数据。"""
        if self._eof or self._remaining <= 0:
            self._eof = True
            return False
        want = min(_CHUNK, self._remaining)
        chunk = self._stream.read(want)
        if not chunk:
            self._eof = True
            return False
        self._remaining -= len(chunk)
        self._buf += chunk
        return True

    def find(self, marker: bytes) -> int:
        """返回 marker 在缓冲中的位置；找不到返回 -1（已尽量拉取到 EOF）。"""
        while marker not in self._buf:
            if not self._pull():
                break
        return self._buf.find(marker)

    def consume(self, n: int) -> None:
        self._buf = self._buf[n:]

    def take_through(self, marker: bytes, max_bytes: int | None = None) -> bytes:
        """取出 marker 之前的数据并消费 marker；EOF 仍找不到则报错。"""
        pos = self.find(marker)
        if pos < 0:
            raise MultipartError("请求体在 multipart 边界处截断")
        if max_bytes is not None and pos > max_bytes:
            raise MultipartError("字段内容超出大小限制")
        data = self._buf[:pos]
        self._buf = self._buf[pos + len(marker):]
        return data

    def expect(self, marker: bytes) -> None:
        while len(self._buf) < len(marker):
            if not self._pull():
                raise MultipartError(f"multipart 语法错误：期望 {marker!r}，请求体已结束")
        if not self._buf.startswith(marker):
            raise MultipartError(f"multipart 语法错误：期望 {marker!r}")
        self._buf = self._buf[len(marker):]

    def peek2(self) -> bytes:
        while len(self._buf) < 2 and not self._eof:
            self._pull()
        return self._buf[:2]

    def copy_file(self, out, boundary: bytes) -> int:
        """把文件数据复制到 out，剥掉结尾 CRLF，返回写入字节数。

        结束标记为 CRLF + "--" + boundary；消费后缓冲停在 boundary 之后。
        关键：marker 在文件最末尾，绝不能先把整个 part 拉进缓冲。
        每轮先在现有缓冲里找 marker；找不到就吐出除“marker 前缀保留区”
        外的数据，再拉下一块。EOF 时对保留区做最后一次判定，
        避免在 keep-alive 连接上对 wsgi.input 做阻塞式空读。
        """
        marker = _CRLF + _DASHES + boundary
        written = 0
        while True:
            pos = self._buf.find(marker)
            if pos >= 0:
                out.write(self._buf[:pos])
                written += pos
                self._buf = self._buf[pos + len(marker):]
                return written
            # 现有缓冲没有完整 marker：保留可能是 marker 前缀的尾部，其余立即落盘
            keep = min(len(self._buf), len(marker) - 1)
            emit_n = len(self._buf) - keep
            if emit_n > 0:
                out.write(self._buf[:emit_n])
                written += emit_n
                self._buf = self._buf[emit_n:]
            if not self._pull():
                # 连接已到 EOF：若保留区恰好是完整 marker 则收尾，否则报错
                pos = self._buf.find(marker)
                if pos >= 0:
                    out.write(self._buf[:pos])
                    written += pos
                    self._buf = self._buf[pos + len(marker):]
                    return written
                raise MultipartError("请求体在文件数据结束前截断")


def parse_multipart(environ, spill_dir: str):
    ctype = environ.get("CONTENT_TYPE", "")
    m = re.search(r"boundary=([^;]+)", ctype)
    if not m:
        raise MultipartError("Content-Type 缺少 boundary 参数")
    boundary = m.group(1).strip().strip('"').encode("latin-1")
    if not boundary:
        raise MultipartError("multipart boundary 为空")

    try:
        length = int(environ.get("CONTENT_LENGTH", "") or 0)
    except ValueError as exc:
        raise MultipartError("Content-Length 不是整数") from exc
    if length <= 0:
        raise MultipartError("请求体为空")

    scanner = _Scanner(environ["wsgi.input"], length)
    scanner._pull()

    fields: dict[str, str] = {}
    files: dict[str, tuple[str, str]] = {}
    delim = _DASHES + boundary

    # 跳过 preamble，定位第一个 boundary
    scanner.take_through(delim)

    while True:
        tail = scanner.peek2()
        if tail == b"--":
            scanner.expect(b"--")
            break  # 结束 boundary；epilogue 忽略
        if tail != _CRLF:
            raise MultipartError("multipart boundary 之后应为 CRLF 或 --")
        scanner.expect(_CRLF)

        header_raw = scanner.take_through(_CRLF + _CRLF)
        headers = _parse_header_block(header_raw)
        disp = headers.get("content-disposition")
        if not disp or "name" not in disp:
            raise MultipartError("multipart 部分缺少 Content-Disposition 或 name")
        name = disp["name"]
        filename = disp.get("filename")

        if filename is not None:
            fd, tmp_path = tempfile.mkstemp(prefix="upload-", dir=spill_dir)
            try:
                with os.fdopen(fd, "wb") as out:
                    size = scanner.copy_file(out, boundary)
                if size == 0:
                    os.unlink(tmp_path)
                    raise MultipartError("上传的文件为空")
            except Exception:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
                raise
            files[name] = (tmp_path, filename)
        else:
            raw_value = scanner.take_through(_CRLF + delim, max_bytes=_MAX_TEXT_BYTES)
            try:
                fields[name] = raw_value.decode("utf-8", errors="strict")
            except UnicodeDecodeError as exc:
                raise MultipartError("文本字段必须为 UTF-8 编码") from exc

    return fields, files
