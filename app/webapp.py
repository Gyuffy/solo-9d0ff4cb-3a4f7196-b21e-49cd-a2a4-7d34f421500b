"""档案 ZIP 编码修复 Web 应用（纯标准库 WSGI）。

路由：
  GET  /                     上传表单
  POST /analyze              接收 ZIP，结构校验 + CRC 流式校验，进入改名页
  GET  /session/<id>         回看改名页（可用 ?enc=gbk|cp437 切换候选编码）
  POST /convert              校验新页名唯一性，流式生成并下载 UTF-8 新 ZIP
  GET  /health               健康检查（不访问磁盘/会话，任何耗时请求下都可立即响应）

存储模型：
- 上传的原始 ZIP 只在 /analyze 期间存在；校验完成后立即重写为一份**规范化
  压缩数据包**（archive.bin，Stored 页可压时转为 Deflate），然后删除原包。
  因此会话不再占用原包体积，后续改编码、改名都只改页名，复用同一份数据包。
- 下载不再落成品文件，而是从数据包逐块拼装 ZIP 字节流式回传；多个下载各自
  独立读取数据包，互不影响，也不会为每路下载额外占用磁盘。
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
ARCHIVE_NAME = "archive.bin"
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
    """序列化规范化数据包中的条目。

    页码/CRC/解压长度与原条目一致；编辑页据此展示页数、尺寸与 CRC，
    下载时据此从数据包定位压缩字节。
    """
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
    # 唯一临时名：同一会话被并发改写编码时不会互相踩踏
    import tempfile
    fd, tmp = tempfile.mkstemp(prefix=META_NAME + ".", suffix=".tmp",
                               dir=session_path)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, os.path.join(session_path, META_NAME))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_meta(cfg: AppConfig, session_id: str) -> dict | None:
    if not session_id or len(session_id) != 32 or not all(c in "0123456789abcdef" for c in session_id):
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
<p class="muted">上传来自旧光盘的扁平 ZIP（无加密、无子目录、无数据描述符，条目为 Stored 或 Deflate），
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
<li>仅接收未加密、无子目录、无数据描述符的 ZIP，压缩方式支持 Stored 与 Deflate；</li>
<li>坏魔数、截断、CRC 不符、本地头与目录不符、条目重叠或越界、Deflate 超长或带尾字节，
    都会说明原因，且当次不产出成品；进程与其他请求不受影响；</li>
<li>同名页会分组列出，可逐页改名；全部页名唯一后才能下载新 ZIP；</li>
<li>新 ZIP 统一 UTF-8 页名，本地头直接带 CRC 与尺寸；逐页重新压缩，单页压缩后
    不超原条目与解压长度，可压的 Stored 页不再占原体积；</li>
<li>每页解压字节、CRC 与页序与原条目一致；下载均独立流式生成，可多路并发；</li>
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
        if e_dict.get("original_method") is not None and \
                e_dict["original_method"] != method:
            tags.append(
                '<span class="tag stored">Stored → Deflate</span>'
                if e_dict["original_method"] == zipx.METHOD_STORED
                else '<span class="tag">Deflate → Stored</span>'
            )
        else:
            tags.append(
                '<span class="tag stored">Stored</span>'
                if method == zipx.METHOD_STORED else '<span class="tag">Deflate</span>'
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


def _discard_session(cfg: AppConfig, sid: str) -> None:
    shutil.rmtree(os.path.join(cfg.session_dir, sid), ignore_errors=True)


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
            _discard_session(cfg, sid)
            return _error_page(f"上传内容无法解析：{exc}")

        if "zipfile" not in files:
            _discard_session(cfg, sid)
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
            _discard_session(cfg, sid)
            alt = "cp437" if encoding == "gbk" else "gbk"
            return _error_page(
                f"按 {encoding.upper()} 解码页名失败：{exc}。"
                f"请返回改用 {alt.upper()} 重新上传。"
            )
        except ZipError as exc:
            _discard_session(cfg, sid)
            return _error_page(str(exc))

        # CRC / Deflate 全量流式校验：任何一页失败，当次无成品
        try:
            zipx.verify_entries(upload_path, entries, encoding)
        except EntryErrorGroup as group:
            _discard_session(cfg, sid)
            details = [
                f"第 {x.entry_index + 1} 页「{x.name}」：{x}" for x in group.failures
            ]
            return _error_page("一个或多个页条目数据校验未通过（CRC 不符或数据流损坏）。", details)
        except ZipError as exc:
            _discard_session(cfg, sid)
            return _error_page(str(exc))

        # 规范化：可压的 Stored 页转 Deflate，之后删除原包；后续改名/改编码复用该数据包
        archive_path = os.path.join(session_path, ARCHIVE_NAME)
        placeholder = [f"page-{i + 1:04d}.bin" for i in range(len(entries))]
        try:
            zipx.write_utf8_zip(upload_path, entries, placeholder, archive_path)
            archive_entries = zipx.parse_zip(archive_path)
        except (ZipError, EntryErrorGroup) as exc:
            _discard_session(cfg, sid)
            return _error_page(f"转换失败：{exc}")
        finally:
            # 原始上传不再需要：保留页名原始字节（meta），数据由规范化包提供
            try:
                os.unlink(upload_path)
            except OSError:
                pass
        if len(archive_entries) != len(entries):
            _discard_session(cfg, sid)
            return _error_page("规范化数据包条目数不符，转换中止")

        archive_meta = []
        for orig, arc in zip(entries, archive_entries):
            item = entry_to_dict(arc)
            # 页名原始字节保留原值（规范化包页名是占位名），供编辑页与编码切换使用
            item["raw_name"] = orig.raw_name.hex()
            item["utf8_flagged"] = orig.utf8_flagged
            item["original_method"] = orig.method
            item["original_compressed_size"] = orig.compressed_size
            archive_meta.append(item)

        meta = {
            "id": sid,
            "created": time.time(),
            "encoding": encoding,
            "original_filename": original_filename,
            "archive_size": os.path.getsize(archive_path),
            "entries": archive_meta,
        }
        save_meta(session_path, meta)
        return _edit_page(meta, encoding, _decode_all(entries, encoding))
    except Exception as exc:  # 兜底：保证不泄露堆栈，且清理半成品
        _discard_session(cfg, sid)
        return _error_page(f"服务器内部错误：{exc}", status="500 Internal Server Error")


def _raw_names(meta: dict, encoding: str) -> list[str]:
    entries = [entry_from_dict(d) for d in meta["entries"]]
    return _decode_all(entries, encoding)


def handle_convert(cfg: AppConfig, environ) -> tuple[str, list, bytes] | "_ZipStream":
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
    archive_path = os.path.join(session_path, ARCHIVE_NAME)
    if not os.path.isfile(archive_path):
        return _error_page("会话数据已被清理，请重新上传。", status="404 Not Found")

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

    # 流式生成：数据块来自规范化包，页名/头部按本次请求实时拼装
    archive_entries = [entry_from_dict(d) for d in meta["entries"]]
    download_name = "converted-" + sid[:8] + ".zip"
    return _zip_stream(archive_path, archive_entries, names, download_name)


def _entry_local_header(e: Entry, name_len: int) -> bytes:
    import struct
    return struct.pack(
        "<4sHHHHHIIIHH",
        zipx.LOCAL_FILE_SIG, 20, zipx.FLAG_UTF8, e.method, 0, 0x21,
        e.crc32, e.compressed_size, e.uncompressed_size, name_len, 0,
    )


def _entry_central_header(e: Entry, name_len: int, offset: int) -> bytes:
    import struct
    return struct.pack(
        "<4sHHHHHHIIIHHHHHII",
        zipx.CENTRAL_DIR_SIG, 0x0314, 20, zipx.FLAG_UTF8, e.method, 0, 0x21,
        e.crc32, e.compressed_size, e.uncompressed_size, name_len, 0, 0, 0, 0, 0, offset,
    )


def _stream_size(entries: list[Entry], encoded_names: list[bytes]) -> int:
    total = 22  # EOCD
    for e, nb in zip(entries, encoded_names):
        total += 30 + len(nb) + e.compressed_size
        total += 46 + len(nb)
    return total


class _ZipStream:
    """WSGI 流式 ZIP 响应：每次请求独立拼装，连续慢读多路互不干扰。"""

    def __init__(self, archive_path: str, entries: list[Entry], names: list[str],
                 download_name: str):
        encoded = [n.encode("utf-8") for n in names]
        self.archive_path = archive_path
        self.entries = entries
        self.names = encoded
        self.size = _stream_size(entries, encoded)
        self.headers = [
            ("Content-Type", "application/zip"),
            ("Content-Length", str(self.size)),
            ("Content-Disposition",
             f"attachment; filename*=UTF-8''{quote(download_name)}; "
             f'filename="{download_name}"'),
            ("X-Content-Type-Options", "nosniff"),
            ("Cache-Control", "no-store"),
        ]

    def __iter__(self):
        with open(self.archive_path, "rb") as f:
            local_offsets: list[int] = []
            offset = 0
            for e, nb in zip(self.entries, self.names):
                local_offsets.append(offset)
                yield _entry_local_header(e, len(nb))
                yield nb
                f.seek(e.data_offset)
                remaining = e.compressed_size
                while remaining > 0:
                    chunk = f.read(min(zipx.CHUNK_SIZE, remaining))
                    if not chunk:
                        raise IOError("规范化数据包在下载时被截断")
                    remaining -= len(chunk)
                    yield chunk
                offset += 30 + len(nb) + e.compressed_size
            cd_offset = offset
            for e, nb, local_offset in zip(self.entries, self.names, local_offsets):
                yield _entry_central_header(e, len(nb), local_offset)
                yield nb
                offset += 46 + len(nb)
            import struct
            yield struct.pack(
                "<4sHHHHIIH",
                zipx.EOCD_SIG, 0, 0, len(self.entries), len(self.entries),
                offset - cd_offset, cd_offset, 0,
            )


def _zip_stream(archive_path: str, entries: list[Entry], names: list[str],
                download_name: str) -> "_ZipStream":
    return _ZipStream(archive_path, entries, names, download_name)


# ---------------------------------------------------------------- WSGI 入口


# ---------------------------------------------------------------- WSGI 入口

class Application:
    def __init__(self, data_dir: str):
        self.cfg = AppConfig(data_dir)

    def __call__(self, environ, start_response):
        method = environ.get("REQUEST_METHOD", "GET")
        if method == "HEAD":
            method = "GET"  # 响应体由 HTTP 适配器丢弃，仅返回头部
        path = environ.get("PATH_INFO", "/")
        try:
            if path == "/health":
                start_response("200 OK", [("Content-Type", "text/plain; charset=utf-8")])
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
                    try:
                        names = _raw_names(meta, encoding)
                    except UnicodeDecodeError:
                        names = _raw_names(meta, meta.get("encoding", "gbk"))
                        encoding = meta.get("encoding", "gbk")
                    status, headers, body = _edit_page(meta, encoding, names)
            elif path == "/convert" and method == "POST":
                result = handle_convert(self.cfg, environ)
                if isinstance(result, _ZipStream):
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
