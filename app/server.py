"""服务入口。

本地开发：python3 -m app.server

使用标准库 ``ThreadingHTTPServer`` + 自定义 WSGI 适配器：
- 每个连接独立线程：慢速上传/下载不会阻塞 /health 或其他会话的请求；
- 响应按固定 16 KiB 小块流式写出，不做整体缓冲，几十 MiB 下载也只占用
  常量级内存；
- 请求体同样按小块从 socket 读入（multipart 解析器边读边落盘），
  上传大包不会把整个请求体读进内存；
- Content-Length 由上层的流式响应提供；普通页面在适配器内一次性拼装并
  补上长度，保证 HTTP/1.1 keep-alive 正确收尾。

若环境装有 waitress，可用 ``APP_SERVER=waitress`` 切回（多线程模式）。
"""

from __future__ import annotations

import os
import socket
import socketserver
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .webapp import Application

IO_CHUNK = 16 * 1024
SOCKET_TIMEOUT = 600


class _BytesReader:
    def __init__(self, data: bytes):
        self._data = data

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            n = len(self._data)
        data, self._data = self._data[:n], self._data[n:]
        return data


class _BodyReader:
    """把请求体包装成 read(n) 流，严格按 Content-Length 截断。"""

    def __init__(self, handler: "Handler"):
        try:
            self._remaining = int(handler.headers.get("Content-Length", "0") or 0)
        except ValueError:
            self._remaining = 0
        self._rfile = handler.rfile

    @property
    def remaining(self) -> int:
        return self._remaining

    def read(self, n: int = -1) -> bytes:
        if self._remaining <= 0:
            return b""
        if n is None or n < 0:
            n = self._remaining
        n = min(n, self._remaining)
        data = self._rfile.read(n)
        if not data:
            return b""
        self._remaining -= len(data)
        return data

    def readline(self, limit: int = -1) -> bytes:
        if self._remaining <= 0:
            return b""
        line = self._rfile.readline(limit)
        self._remaining -= len(line)
        return line


class _NullErrors:
    def write(self, msg):
        pass

    def flush(self):
        pass


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ArchiveZipFix/1.0"
    wbufsize = 0

    def log_message(self, fmt, *args):
        pass

    # ---------------------------------------------------------------- 请求环境

    def _environ(self, body):
        headers = self.headers
        try:
            length = int(headers.get("Content-Length", "0") or 0)
        except ValueError:
            length = 0
        if body is None:
            body = _BodyReader(self)
            length = body.remaining
        else:
            body = _BytesReader(body)
        environ = {
            "REQUEST_METHOD": self.command,
            "SCRIPT_NAME": "",
            "PATH_INFO": self.path.split("?", 1)[0],
            "QUERY_STRING": self.path.split("?", 1)[1] if "?" in self.path else "",
            "SERVER_NAME": self.server.server_address[0],
            "SERVER_PORT": str(self.server.server_address[1]),
            "SERVER_PROTOCOL": self.request_version,
            "CONTENT_TYPE": headers.get("Content-Type", ""),
            "CONTENT_LENGTH": str(length),
            "wsgi.version": (1, 0),
            "wsgi.url_scheme": "http",
            "wsgi.input": body,
            "wsgi.errors": _NullErrors(),
            "wsgi.multithread": True,
            "wsgi.multiprocess": False,
            "wsgi.run_once": False,
        }
        for k, v in headers.items():
            key = "HTTP_" + k.upper().replace("-", "_")
            if key not in ("HTTP_CONTENT_TYPE", "HTTP_CONTENT_LENGTH"):
                environ[key] = v
        return environ

    # ---------------------------------------------------------------- 分发

    def _handle(self):
        record = {}
        head_only = self.command == "HEAD"

        def start_response(status, response_headers, exc_info=None):
            record["status"] = status
            record["headers"] = list(response_headers)

        length_header = self.headers.get("Content-Length", "0")
        try:
            n = int(length_header or 0)
        except ValueError:
            n = 0
        # 小请求体（表单）一次读完；大上传交给 _BodyReader 流式读取
        small_body = None
        if n <= 64 * 1024:
            small_body = self.rfile.read(n) if n > 0 else b""

        try:
            result = self.server.app(self._environ(small_body), start_response)
        except Exception as exc:
            self._send_error_page(500, f"服务器内部错误：{exc}")
            return

        if not isinstance(result, (list, tuple)):
            # 流式响应（ZIP 下载），逐块写出（HEAD 只发头部）
            self._send_headers(record)
            if head_only:
                close = getattr(result, "close", None)
                if close:
                    close()
                return
            try:
                for chunk in result:
                    if chunk:
                        self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
            finally:
                close = getattr(result, "close", None)
                if close:
                    close()
            return

        body = b"".join(result)
        headers = record.get("headers", [])
        if not any(k.lower() == "content-length" for k, _v in headers):
            headers = headers + [("Content-Length", str(len(body)))]
        self._send_headers(record, headers_override=headers)
        if head_only:
            return
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _send_headers(self, record, headers_override=None):
        status = record.get("status", "500 Internal Server Error")
        headers = headers_override or record.get("headers", [])
        code = int(status.split()[0])
        reason = status.split(None, 1)[1] if " " in status else ""
        self.send_response_only(code, reason)
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()

    def _send_error_page(self, code: int, message: str):
        body = message.encode("utf-8")
        self.send_response_only(code, "ERR")
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def do_HEAD(self):
        self._handle()


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128

    def __init__(self, addr, handler_cls, application):
        self.app = application
        super().__init__(addr, handler_cls)

    def server_bind(self):
        super().server_bind()
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)


def main() -> None:
    data_dir = os.environ.get("APP_DATA_DIR", "/data")
    host = os.environ.get("APP_HOST", "0.0.0.0")
    port = int(os.environ.get("APP_PORT", "8000"))
    application = Application(data_dir)

    if os.environ.get("APP_SERVER") == "waitress":
        try:
            from waitress import serve
            print(f"[server] waitress listening on {host}:{port} (data={data_dir})", flush=True)
            serve(application, host=host, port=port, threads=8,
                  max_request_body_size=512 * 1024 * 1024)
            return
        except ImportError:
            pass

    socketserver.TCPServer.timeout = SOCKET_TIMEOUT
    httpd = Server((host, port), Handler, application)
    print(f"[server] threaded stdlib listening on {host}:{port} (data={data_dir})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        httpd.server_close()


if __name__ == "__main__":
    main()
