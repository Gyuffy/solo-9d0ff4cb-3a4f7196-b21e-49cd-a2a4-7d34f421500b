# 旧光盘 ZIP 页名编码修复服务

档案员把旧光盘里的 ZIP 上传到网页后，为未标 UTF-8 的页名选择 **GBK** 或 **CP437**
（标了 UTF-8 的条目始终按标记读取）；网页把同名页分组列出、可逐页改名；
所有页名唯一后才能下载新 ZIP。新包统一使用 UTF-8 页名，且每页解压内容与原条目
**逐字节一致**。

整个应用仅依赖 **Python 标准库**（自定义流式 ZIP 读写 + WSGI 服务），
可通过 Docker Compose 一键启动，处理 96 MiB 样包时服务进程峰值 RSS 约 **21 MiB**
（上限 64 MiB）。

## 需求对照

| 需求 | 实现 |
| --- | --- |
| 未标 UTF-8 的页名可选 GBK / CP437 | 上传表单选择候选编码；`zipx.decode_name` 对带 `0x0800` 标志的条目强制按 UTF-8 严格解码，其余按所选编码解码 |
| 标了 UTF-8 的按标记读取 | 中心目录读取语言标志位，标记条目忽略候选编码，始终 UTF-8 |
| 网页分开列出同名页、可逐页改名 | 编辑页对重名页高亮并标注“同名页 ×N”，每页一个改名输入框 |
| 页名唯一后才能下载 | 服务端再次校验非空、无路径分隔符、无空字节、长度与唯一性；不满足则回到编辑页并标红 |
| 新 ZIP 统一 UTF-8 页名 | 输出本地头/中心目录均置 UTF-8 标志，页名以 UTF-8 写入 |
| 解压后每页内容与原条目逐字节一致 | 压缩字节（Stored/Deflate）按偏移原样搬运，CRC、压缩方式、尺寸全部保留，不重新压缩 |
| 仅接收未加密、无子目录 ZIP，支持 Stored/Deflate | 解析期拒绝加密标志、路径分隔符、目录条目、其它压缩方式、数据描述符、分卷/ZIP64 |
| 坏包头 / 截断 / CRC 不符要说明原因，且当次无成品 | 结构错误抛中文 `ZipError`；条目数据错误（CRC、Deflate 损坏、尺寸不符）逐条收集展示；失败即删除上传、绝不生成成品 |
| 96 MiB 样包，含两张同名不同页 | `samples/sample_gbk_96MiB.zip`：12 页 × 8 MiB = 96 MiB，第 6、7 页同名，Stored/Deflate 混合，GBK 无标志 |
| 末页损坏副本 | `samples/sample_gbk_96MiB_corrupt.zip`：末页数据区翻转 1 字节，触发 CRC 不符 |
| 转换两份样包峰值 RSS ≤ 64 MiB | 全流程 64 KiB 分块、文件落临时盘、内存不持有整包；实测 VmHWM ≈ 21 MiB |
| Docker Compose 启动 | 见下文 |

## 目录结构

```
app/
  zipx.py        流式 ZIP 解析、校验、UTF-8 重写（无第三方依赖）
  multipart.py   流式 multipart/form-data 解析（文件直接落临时盘）
  webapp.py      WSGI 应用：上传、改名页、唯一性校验、成品下载
  server.py      入口：有 waitress 用 waitress，否则回退标准库 wsgiref
tools/
  make_samples.py      生成两份样包
  http_e2e_check.py    真实 HTTP 端到端 + 峰值 RSS 测量
tests/
  test_app.py          单元 / 端到端测试（24 项，纯标准库）
samples/               生成产物（约 96 MiB ×2）
Dockerfile
docker-compose.yml
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000
```

- 上传与会话写入命名卷 `archive-data`（容器内 `/data`），会话保留 1 小时后自动清理；
- `mem_limit: 96m` 作为容器硬上限；应用自身实测峰值约 21 MiB，需求的 64 MiB 是进程级约束；
- 样包以只读方式挂在容器内 `/samples`。

停止：`docker compose down`（加 `-v` 同时删除数据卷）。

## 本地直接运行（无需 Docker）

```bash
python3 -m app.server            # 默认 0.0.0.0:8000，数据目录取 $APP_DATA_DIR 或 /data
APP_DATA_DIR=./data APP_PORT=8000 python3 -m app.server
```

## 重新生成样包

```bash
python3 tools/make_samples.py
```

样包规格：12 个条目，每条解压后恰好 8 MiB（合计 100,663,296 字节 = 96 MiB）；
页名以 GBK 编码且不置 UTF-8 标志；第 6、7 页都叫 `重名页.txt` 但内容不同；
末页 `末页-损坏目标.bin` 为 Stored，损坏副本翻转其首字节。

## 运行测试与内存验证

```bash
# 单元 + 进程内端到端（24 项）
python3 tests/test_app.py

# 真实 HTTP 全流程 + /proc VmHWM 峰值 RSS（会启动临时服务，处理两份 96 MiB 样包）
python3 tools/http_e2e_check.py
```

`http_e2e_check.py` 会验证：

1. 上传正常样包 → 页面列出 12 页并标出重名；
2. 不改名直接提交被拦截；
3. 改名后下载，新 ZIP 全部带 UTF-8 标志、页名唯一、逐字节内容与 CRC 一致；
4. 上传损坏副本 → 返回 400 说明 CRC 不符、指出损坏页、无成品残留；
5. 输出服务进程生命周期峰值 RSS 并断言 ≤ 64 MiB。

## 内存控制要点

- ZIP 解析只读中心目录与本地头（几十字节/条），压缩数据始终按 64 KiB 分块处理；
- 上传 multipart 文件直接写入会话目录临时文件，不进入内存；
- CRC 校验与重写都以分块流式进行，Deflate 使用 `zlib.decompressobj(-15)` 增量解压；
- 成品 ZIP 同样边读边写到磁盘，下载时再分块回传；
- 服务单线程串行处理请求，避免并发把多份大归档同时带入内存。

## 错误处理一览

| 情况 | 页面提示要点 |
| --- | --- |
| 非 ZIP / 缺 EOCD | 找不到 ZIP 结束记录 |
| 中心目录或本地头签名坏 | 对应包头签名损坏 |
| 归档截断 | 数据区/包头超出文件末尾、缺少 N 字节 |
| 加密条目 | 不接收加密 ZIP |
| 含子目录 | 不接收含路径分隔符/目录条目的 ZIP |
| 不支持的压缩方式 | 仅支持 Stored 与 Deflate |
| CRC 不符 | 给出包头 CRC 与实际 CRC、指出第几页 |
| Deflate 流损坏 | 条目级错误，指出页码与 zlib 原因 |
| 页名重复/非法 | 编辑页逐行标红，阻止下载 |
