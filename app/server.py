"""服务入口。

本地开发：python3 -m app.server
容器内同样使用该模块；若环境安装了 waitress 则自动使用，
否则回退到标准库 wsgiref（单线程，流式处理，内存占用更低）。
"""

from __future__ import annotations

import os

from .webapp import Application


def main() -> None:
    data_dir = os.environ.get("APP_DATA_DIR", "/data")
    host = os.environ.get("APP_HOST", "0.0.0.0")
    port = int(os.environ.get("APP_PORT", "8000"))
    application = Application(data_dir)

    try:
        from waitress import serve

        print(f"[server] waitress listening on {host}:{port} (data={data_dir})", flush=True)
        # threads=1：串行处理转换请求，保证峰值 RSS 可预测
        serve(application, host=host, port=port, threads=1,
              max_request_body_size=512 * 1024 * 1024)
    except ImportError:
        from wsgiref.simple_server import WSGIServer, WSGIRequestHandler

        class _QuietHandler(WSGIRequestHandler):
            def log_message(self, fmt, *args):  # 静音访问日志
                pass

        httpd = WSGIServer((host, port), _QuietHandler)
        httpd.set_app(application)
        print(f"[server] wsgiref listening on {host}:{port} (data={data_dir})", flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            httpd.server_close()


if __name__ == "__main__":
    main()
