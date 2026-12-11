"""档案 ZIP 编码修复 Web 应用（纯标准库 WSGI）。

路由：
  GET  /                     上传表单
  POST /analyze              接收 ZIP，结构校验 + CRC 流式校验，进入改名页
  GET  /session/<id>         回看改名页（可用 ?enc=gbk|cp437 切换候选编码）
  POST /convert              校验新页名唯一性，生成 UTF-8 新 ZIP 并下载
  GET  /health               健康检查
"""

from __future__ import annotations

import html
import json
import os
import secrets
import shutil
import time
from urllib.parse import quote

from . import zipx
from .multipart import MultipartError, parse_multipart
from .zipx import Entry, EntryErrorGroup, ZipError

MAX_UPLOAD_BYTES = 512 * 1024 * 1024
SESSION_TTL_SECONDS = 3600
UPLOAD_NAME = "upload.zip"
META_NAME = "meta.json"


class AppConfig:
    def __init__(self, data_dir: str):
        self.data_dir = data_dir
        self.session_dir = os.path.join(data_dir, "sessions")
        os.makedirs(self.session_dir, exist_ok=True)
        self.purge_old_sessions()

    def purge_old_sessions(self) -> None:
        now = time.time()
        try:
            for name in os.listdir(self.session_dir):
                path = os.path.join(self.session_dir, name)
                if not os.path.isdir(path):
                    continue
                try:
                    if now - os.path.getmtime(path) > SESSION_TTL_SECONDS:
                        shutil.rmtree(path, ignore_errors=True)
                except OSError:
                    pass
        except OSError:
            pass


# ---------------------------------------------------------------- 序列化辅助

def entry_to_dict(e: Entry) -> dict:
    return {
        "index": e.index,
        "raw_name": e.raw_name.hex(),
        "utf8_flagged": e.utf8_flagged,
        "method": e.method,
        "crc32": e.crc32,
        "compressed_size": e.compressed_size,
        "uncompressed_size": e.uncompressed_size,
        "local_header_offset": e.local_header_offset,
        "data_offset": e.data_offset,
    }


def entry_from_dict(d: dict) -> Entry:
    return Entry(
        index=d["index"],
        raw_name=bytes.fromhex(d["raw_name"]),
        utf8_flagged=d["utf8_flagged"],
        method=d["method"],
        crc32=d["crc32"],
        compressed_size=d["compressed_size"],
        uncompressed_size=d["uncompressed_size"],
        local_header_offset=d["local_header_offset"],
        data_offset=d["data_offset"],
    )


def save_meta(session_path: str, meta: dict) -> None:
    tmp = os.path.join(session_path, META_NAME + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False)
    os.replace(tmp, os.path.join(session_path, META_NAME))


def load_meta(cfg: AppConfig, session_id: str) -> dict | None:
    if not session_id or not all(c in "0123456789abcdef" for c in session_id):
        return None
    path = os.path.join(cfg.session_dir, session_id, META_NAME)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


# ---------------------------------------------------------------- HTML 模板

_BASE_CSS = """
body{font-family:"Noto Sans CJK SC","Microsoft YaHei",sans-serif;margin:0;background:#f4f6f8;color:#1f2933}
.wrap{max-width:980px;margin:32px auto;background:#fff;border:1px solid #e4e7eb;border-radius:10px;padding:28px 34px}
h1{font-size:22px;margin:0 0 6px} h2{font-size:18px;margin:24px 0 10px}
.muted{color:#7b8794;font-size:13px}
table{border-collapse:collapse;width:100%;margin-top:10px;font-size:14px}
th,td{border:1px solid #d9e2ec;padding:8px 10px;text-align:left;vertical-align:top}
th{background:#f0f4f8}
tr.dup td{background:#fff3f3}
.tag{display:inline-block;padding:1px 8px;border-radius:10px;font-size:12px;background:#e1ecf7;color:#244b6e}
.tag.stored{background:#e6f4ea;color:#1e6b37}
.tag.utf8{background:#f3e8fd;color:#5b2a86}
.err{background:#fdecea;border:1px solid #f5c2c0;color:#a02622;border-radius:8px;padding:12px 16px;margin:14px 0;white-space:pre-wrap}
.ok{background:#e8f5ee;border:1px solid #b7e0c6;color:#1e6b37;border-radius:8px;padding:12px 16px;margin:14px 0}
input[type=text]{width:100%;box-sizing:border-box;padding:6px 8px;border:1px solid #bcccdc;border-radius:6px;font-size:14px}
select,button{padding:7px 14px;border-radius:6px;border:1px solid #bcccdc;background:#fff;font-size:14px}
button.primary{background:#1f6feb;border-color:#1f6feb;color:#fff}
button.primary:hover{background:#1858c4}
form.inline{display:inline}
.pill{font-size:12px;color:#a02622;font-weight:600}
code{background:#f0f4f8;padding:1px 5px;border-radius:4px}
"""


def _page(title: str, body: str, status: str = "200 OK") -> tuple[str, list[tuple[str, str]], bytes]:
    doc = (
        "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        f"<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>{html.escape(title)}</title><style>{_BASE_CSS}</style></head>"
        f"<body><div class=\"wrap\">{body}</div></body></html>"
    )
    return status, [("Content-Type", "text/html; charset=utf-8")], doc.encode("utf-8")


def _error_page(message: str, details: list[str] | None = None, status: str = "400 Bad Request"):
    body = ["<h1>无法处理该归档</h1>", f'<div class="err">{html.escape(message)}</div>']
    if details:
        body.append("<h2>条目级详情</h2><ul>")
        for d in details:
            body.append(f"<li>{html.escape(d)}</li>")
        body.append("</ul>")
    body.append('<p><a href="/">← 返回上传新的 ZIP</a></p>')
    body.append('<p class="muted">按要求，本次不会产出任何成品 ZIP。</p>')
    return _page("处理失败", "".join(body), status)


def _index_page():
    body = f"""
<h1>旧光盘 ZIP 页名编码修复</h1>
<p class="muted">上传来自旧光盘的扁平 ZIP（无加密、无子目录，条目为 Stored 或 Deflate），
为未标 UTF-8 的页名选择正确编码，逐页解决重名后下载统一 UTF-8 页名的新 ZIP。</p>
<form method="post" action="/analyze" enctype="multipart/form-data">
  <h2>1. 选择旧包</h2>
  <p><input type="file" name="zipfile" accept=".zip,application/zip" required></p>
  <h2>2. 未标 UTF-8 页名的候选编码</h2>
  <p><select name="encoding">
    <option value="gbk" selected>GBK（简体中文 Windows / 常见光盘乱码）</option>
    <option value="cp437">CP437（DOS / 西文光盘）</option>
  </select></p>
  <p class="muted">带 UTF-8 标记（语言标志位 0x0800）的条目始终按其标记读取，不受此选择影响。</p>
  <p><button class="primary" type="submit">上传并校验</button></p>
</form>
<h2>服务规则</h2>
<ul class="muted">
<li>仅接收未加密、无子目录的 ZIP，压缩方式支持 Stored 与 Deflate；</li>
<li>坏包头、归档截断、CRC 不符都会说明原因，且当次不产出成品；</li>
<li>同名页会分组列出，可逐页改名；全部页名唯一后才能下载新 ZIP；</li>
<li>新 ZIP 统一使用 UTF-8 页名，压缩数据原样复制，每页内容与原条目逐字节一致；</li>
<li>上传上限 {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB，会话保留 1 小时后自动清理。</li>
</ul>
"""
    return _page("上传旧 ZIP", body)


def _edit_page(meta: dict, encoding: str, names: list[str], errors: list[str] | None = None,
               notice: str | None = None):
    entries = meta["entries"]
    counts: dict[str, int] = {}
    for n in names:
        counts[n] = counts.get(n, 0) + 1
    dup_names = {n for n, c in counts.items() if c > 1}

    rows = []
    for e_dict, current_name in zip(entries, names):
        idx = e_dict["index"]
        is_dup = current_name in dup_names
        cls = ' class="dup"' if is_dup else ""
        tags = []
        if e_dict["utf8_flagged"]:
            tags.append('<span class="tag utf8">UTF-8 标记</span>')
        method = e_dict["method"]
        tags.append(
            '<span class="tag stored">Stored</span>' if method == zipx.METHOD_STORED
            else '<span class="tag">Deflate</span>'
        )
        if is_dup:
            tags.append('<span class="pill">同名页 ×%d</span>' % counts[current_name])
        err_html = ""
        if errors and idx < len(errors) and errors[idx]:
            err_html = f'<div class="err" style="margin:6px 0 0">{html.escape(errors[idx])}</div>'
        rows.append(
            f"<tr{cls}><td>{idx + 1}</td><td>{''.join(tags)}</td>"
            f"<td>{e_dict['uncompressed_size']:,} 字节 / CRC 0x{e_dict['crc32']:08X}</td>"
            f"<td><input type=\"text\" name=\"name_{idx}\" value=\"{html.escape(current_name)}\">"
            f"{err_html}</td></tr>"
        )

    dup_banner = ""
    if dup_names:
        listing = "、".join(sorted(dup_names))
        dup_banner = (
            '<div class="err">以下页名仍存在重复，必须逐页改名后才能下载：'
            f"{html.escape(listing)}</div>"
        )
    notice_html = f'<div class="ok">{html.escape(notice)}</div>' if notice else ""
    err_banner = ""
    if errors:
        general = [x for x in errors if x]
        if general and not dup_banner:
            err_banner = '<div class="err">%s</div>' % html.escape("\n".join(dict.fromkeys(general)))

    body = f"""
<h1>校对页名（会话 {html.escape(meta['id'][:12])}…）</h1>
{notice_html}{err_banner}{dup_banner}
<form method="post" action="/convert">
  <input type="hidden" name="id" value="{html.escape(meta['id'])}">
  <h2>候选编码（切换后按新编码重新解码未标记条目）</h2>
  <p><select name="encoding" onchange="this.form.submit()">
    <option value="gbk"{' selected' if encoding == 'gbk' else ''}>GBK</option>
    <option value="cp437"{' selected' if encoding == 'cp437' else ''}>CP437</option>
  </select>
  <button type="submit" name="action" value="reencode">按所选编码重新解码</button></p>
  <h2>页名列表（共 {len(entries)} 页）</h2>
  <table>
    <tr><th>#</th><th>属性</th><th>原始尺寸 / CRC</th><th>新 ZIP 中的页名（UTF-8）</th></tr>
    {''.join(rows)}
  </table>
  <p style="margin-top:18px">
    <button class="primary" type="submit" name="action" value="convert">全部页名唯一，生成并下载新 ZIP</button>
    <a class="muted" href="/">放弃并上传新包</a>
  </p>
</form>
"""
    return _page("校对页名", body)


# ---------------------------------------------------------------- 业务流程

def _decode_all(entries: list[Entry], encoding: str) -> list[str]:
    return [zipx.decode_name(e, encoding) for e in entries]


def _create_session(cfg: AppConfig) -> str:
    sid = secrets.token_hex(16)
    path = os.path.join(cfg.session_dir, sid)
    os.makedirs(path, mode=0o700)
    return sid


def handle_analyze(cfg: AppConfig, environ) -> tuple[str, list, bytes]:
    length = int(environ.get("CONTENT_LENGTH", "0") or 0)
    if length > MAX_UPLOAD_BYTES:
        return _error_page(f"上传文件过大：上限 {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB")

    sid = _create_session(cfg)
    session_path = os.path.join(cfg.session_dir, sid)
    try:
        try:
            fields, files = parse_multipart(environ, session_path)
        except MultipartError as exc:
            shutil.rmtree(session_path, ignore_errors=True)
            return _error_page(f"上传内容无法解析：{exc}")

        if "zipfile" not in files:
            shutil.rmtree(session_path, ignore_errors=True)
            return _error_page("请求中缺少 ZIP 文件字段（name=zipfile）")
        tmp_upload, original_filename = files["zipfile"]
        encoding = fields.get("encoding", "gbk").lower()
        if encoding not in zipx.SUPPORTED_ENCODINGS:
            encoding = "gbk"

        upload_path = os.path.join(session_path, UPLOAD_NAME)
        os.replace(tmp_upload, upload_path)

        try:
            entries = zipx.parse_zip(upload_path)
            names = _decode_all(entries, encoding)
        except UnicodeDecodeError as exc:
            os.unlink(upload_path)
            alt = "cp437" if encoding == "gbk" else "gbk"
            return _error_page(
                f"按 {encoding.upper()} 解码页名失败：{exc}。"
                f"请返回改用 {alt.upper()} 重新上传。"
            )
        except ZipError as exc:
            os.unlink(upload_path)
            return _error_page(str(exc))

        # CRC / Deflate 全量流式校验：任何一页失败，当次无成品
        try:
            zipx.verify_entries(upload_path, entries, encoding)
        except EntryErrorGroup as group:
            os.unlink(upload_path)
            details = [
                f"第 {x.entry_index + 1} 页「{x.name}」：{x}" for x in group.failures
            ]
            return _error_page("一个或多个页条目数据校验未通过（CRC 不符或数据流损坏）。", details)
        except ZipError as exc:
            os.unlink(upload_path)
            return _error_page(str(exc))

        meta = {
            "id": sid,
            "created": time.time(),
            "encoding": encoding,
            "original_filename": original_filename,
            "entries": [entry_to_dict(e) for e in entries],
        }
        save_meta(session_path, meta)
        return _edit_page(meta, encoding, names)
    except Exception as exc:  # 兜底：保证不泄露堆栈，且清理半成品
        shutil.rmtree(session_path, ignore_errors=True)
        return _error_page(f"服务器内部错误：{exc}", status="500 Internal Server Error")


def handle_convert(cfg: AppConfig, environ) -> tuple[str, list, bytes]:
    # 复用 multipart 解析器读取 urlencoded 小表单：手工读取小体积 body
    try:
        length = int(environ.get("CONTENT_LENGTH", "0") or 0)
    except ValueError:
        return _error_page("Content-Length 非法")
    if length <= 0 or length > 64 * 1024:
        return _error_page("表单内容缺失或超出限制")
    raw = environ["wsgi.input"].read(length)
    if len(raw) != length:
        return _error_page("表单数据被截断")
    from urllib.parse import parse_qs
    form = {k: v[0] for k, v in parse_qs(raw.decode("utf-8"), keep_blank_values=True).items()}

    sid = form.get("id", "")
    meta = load_meta(cfg, sid)
    if meta is None:
        return _error_page("会话不存在或已过期（会话保留 1 小时），请重新上传。",
                           status="404 Not Found")
    session_path = os.path.join(cfg.session_dir, sid)
    upload_path = os.path.join(session_path, UPLOAD_NAME)
    if not os.path.isfile(upload_path):
        return _error_page("原上传文件已被清理，请重新上传。", status="404 Not Found")

    encoding = form.get("encoding", "gbk").lower()
    if encoding not in zipx.SUPPORTED_ENCODINGS:
        return _error_page(f"不支持的编码：{encoding}")
    entries = [entry_from_dict(d) for d in meta["entries"]]

    # 编码切换：重新解码并回到编辑页，忽略本轮手工改名
    action = form.get("action", "")
    if action != "convert" or encoding != meta.get("encoding"):
        try:
            names = _decode_all(entries, encoding)
        except UnicodeDecodeError as exc:
            return _error_page(f"按 {encoding.upper()} 解码失败：{exc}，请改回原编码。")
        meta["encoding"] = encoding
        save_meta(session_path, meta)
        return _edit_page(meta, encoding, names,
                          notice=f"已按 {encoding.upper()} 重新解码未标 UTF-8 的页名，请确认后再生成新 ZIP。")

    # 收集用户提交的页名
    names: list[str] = []
    row_errors: list[str] = []
    for e in entries:
        value = form.get(f"name_{e.index}", "")
        names.append(value)
        row_errors.append(zipx.validate_new_name(value, e.index) or "")

    seen: dict[str, int] = {}
    for i, name in enumerate(names):
        if row_errors[i]:
            continue
        if name in seen:
            row_errors[i] = f"页名「{name}」与第 {seen[name] + 1} 页重复"
        else:
            seen[name] = i
    if any(row_errors):
        return _edit_page(meta, encoding, names, errors=row_errors)

    # 生成 UTF-8 新 ZIP（流式复制压缩字节）
    output_path = os.path.join(session_path, "converted.zip")
    try:
        zipx.write_utf8_zip(upload_path, entries, names, output_path)
    except ZipError as exc:
        if os.path.exists(output_path):
            os.unlink(output_path)
        return _error_page(str(exc))

    download_name = "converted-" + sid[:8] + ".zip"
    return _file_response(output_path, download_name)


class _FileStream:
    """WSGI 流式文件响应载体，区别于普通 HTML 字节响应。"""

    def __init__(self, path: str, download_name: str):
        self.path = path
        self.download_name = download_name
        self.size = os.path.getsize(path)
        self.headers = [
            ("Content-Type", "application/zip"),
            ("Content-Length", str(self.size)),
            ("Content-Disposition",
             f"attachment; filename*=UTF-8''{quote(download_name)}; "
             f'filename="{download_name}"'),
            ("X-Content-Type-Options", "nosniff"),
        ]

    def __iter__(self):
        try:
            with open(self.path, "rb") as f:
                while True:
                    chunk = f.read(zipx.CHUNK_SIZE)
                    if not chunk:
                        break
                    yield chunk
        finally:
            # 发送完成后清理成品（原上传随会话 TTL 清理）
            try:
                os.unlink(self.path)
            except OSError:
                pass


def _file_response(path: str, download_name: str) -> "_FileStream":
    return _FileStream(path, download_name)


# ---------------------------------------------------------------- WSGI 入口

class Application:
    def __init__(self, data_dir: str):
        self.cfg = AppConfig(data_dir)

    def __call__(self, environ, start_response):
        method = environ.get("REQUEST_METHOD", "GET")
        path = environ.get("PATH_INFO", "/")
        try:
            if path == "/health":
                status = "200 OK"
                start_response(status, [("Content-Type", "text/plain; charset=utf-8")])
                return [b"ok\n"]
            if path == "/" and method == "GET":
                status, headers, body = _index_page()
            elif path == "/analyze" and method == "POST":
                status, headers, body = handle_analyze(self.cfg, environ)
            elif path.startswith("/session/") and method == "GET":
                sid = path[len("/session/"):]
                meta = load_meta(self.cfg, sid)
                if meta is None:
                    status, headers, body = _error_page("会话不存在或已过期。",
                                                        status="404 Not Found")
                else:
                    from urllib.parse import parse_qs
                    qs = parse_qs(environ.get("QUERY_STRING", ""))
                    encoding = qs.get("enc", [meta.get("encoding", "gbk")])[0].lower()
                    if encoding not in zipx.SUPPORTED_ENCODINGS:
                        encoding = meta.get("encoding", "gbk")
                    entries = [entry_from_dict(d) for d in meta["entries"]]
                    try:
                        names = _decode_all(entries, encoding)
                    except UnicodeDecodeError:
                        names = _decode_all(entries, meta.get("encoding", "gbk"))
                        encoding = meta.get("encoding", "gbk")
                    status, headers, body = _edit_page(meta, encoding, names)
            elif path == "/convert" and method == "POST":
                result = handle_convert(self.cfg, environ)
                if isinstance(result, _FileStream):
                    start_response("200 OK", result.headers)
                    return result
                status, headers, body = result
            else:
                status, headers, body = _error_page("页面不存在", status="404 Not Found")
        except MultipartError as exc:
            status, headers, body = _error_page(f"上传内容无法解析：{exc}")
        except Exception as exc:  # 最终兜底
            status, headers, body = _error_page(f"服务器内部错误：{exc}",
                                                status="500 Internal Server Error")

        start_response(status, headers)
        return [body]
