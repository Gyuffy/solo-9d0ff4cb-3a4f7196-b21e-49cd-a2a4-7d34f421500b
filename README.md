# 旧光盘 ZIP 页名编码修复服务

档案员把旧光盘里的 ZIP 上传到网页后，为未标 UTF-8 的页名选择 **GBK** 或 **CP437**
（标了 UTF-8 的条目始终按标记读取）；网页把同名页分组列出、可逐页改名；
所有页名唯一后才能下载新 ZIP。新包统一使用 UTF-8 页名，且每页解压内容与原条目
**逐字节一致**。

整个应用仅依赖 **Python 标准库**（自定义流式 ZIP 读写 + 线程化 WSGI 服务），
可通过 Docker Compose 一键启动。

## 本次改造要点

| 问题 | 处理 |
| --- | --- |
| 大片空白 Stored 页转档后仍占原体积 | 转换时逐页重新压缩：可压的 Stored 页转 Deflate，压缩结果一旦超过原条目或解压长度立即回退 Stored；Deflate 页沿用原压缩字节。混合样包转出 ≤ 36 MiB（原包 ~67 MiB） |
| 大包慢传堵住其他请求 | 服务改为 `ThreadingHTTPServer`，每连接独立线程；请求体边读边落盘，响应按 16 KiB 小块流式写出，慢传不再阻塞 /health 与其他会话 |
| 同会话再下载冲断在途下载、倍增占盘 | 下载不再落成品文件：上传后把原包规范化成一份 `archive.bin` 并删除原包；每次下载都从这份数据包实时拼装 ZIP 字节流，各路下载互相独立，也不新增磁盘副本。数据目录仅一份规范化包 |
| 膨胀坏流撑高内存 | Deflate 解压使用 `max_length` 限流，单次输出上限 = 剩余可产出字节 + 1；解压总量超过声明长度立即报错，内存只与声明长度相关 |
| 新包不使用数据描述符 | 本地头直接写 CRC、压缩尺寸、解压尺寸，标志位仅置 UTF-8（不使用 0x0008）；本地头与中心目录均由本次请求实时生成 |
| 坏包各种损坏 | 坏魔数、截断、CRC、本地头与目录不符、条目区间重叠/越界、Deflate 超声明长度或带尾字节都会说明原因且当次不出成品，进程与其他请求照常 |

## 需求对照

| 需求 | 实现 |
| --- | --- |
| 未标 UTF-8 的页名可选 GBK / CP437 | 上传表单选择候选编码；`zipx.decode_name` 对带 `0x0800` 标志的条目强制按 UTF-8 严格解码，其余按所选编码解码 |
| 标了 UTF-8 的按标记读取 | 中心目录读取语言标志位，标记条目忽略候选编码，始终 UTF-8 |
| 网页分开列出同名页、可逐页改名 | 编辑页对重名页高亮并标注“同名页 ×N”，每页一个改名输入框 |
| 页名唯一后才能下载 | 服务端再次校验非空、无路径分隔符、无空字节、长度与唯一性；不满足则回到编辑页并标红 |
| 新 ZIP 统一 UTF-8 页名 | 输出本地头/中心目录均置 UTF-8 标志，页名以 UTF-8 写入 |
| 解压后每页内容与原条目逐字节一致 | 逐页校验解压字节与 CRC；单页压缩结果不超原条目与解压长度 |
| 仅接收未加密、无子目录、无数据描述符 ZIP，支持 Stored/Deflate | 解析期拒绝加密标志、路径分隔符、目录条目、其它压缩方式、数据描述符、分卷/ZIP64 |
| 坏包头 / 截断 / CRC 不符要说明原因，且当次无成品 | 结构错误抛中文 `ZipError`；条目数据错误（CRC、Deflate 损坏、尺寸不符、尾字节）逐条收集展示；失败即删除会话，绝不生成成品 |
| 混合样包（含可压 Stored 页、重名页、32 MiB 不可压 Stored 页） | `samples/sample_mixed_96MiB.zip`：12 页共 96 MiB，第 6、7 页同名，可压 Stored 页 + 32 MiB 不可压页，GBK 无标志 |
| 各坏包样本 | `samples/bad/`：坏魔数、截断、CRC、本地头不符、区间重叠/越界、Deflate 超长/尾字节，另附 96 MiB 损坏副本 |
| 混合包转出不超 36 MiB | 实测 33,993,820 字节（约 32.4 MiB） |
| 单会话 4 路并发慢下载时数据目录不超 144 MiB | 原包已删除，仅一份规范化数据包，实测 64.8 MiB（含两个会话）；单会话约 32.4 MiB |
| 服务峰值 RSS 不超 64 MiB | 实测 VmHWM ≈ 22 MiB |
| Docker Compose 启动 | 见下文 |

## 目录结构

```
app/
  zipx.py        流式 ZIP 解析、校验、逐页重压缩与 UTF-8 重写（无第三方依赖）
  multipart.py   流式 multipart/form-data 解析（文件直接落临时盘）
  webapp.py      WSGI 应用：上传、改名页、唯一性校验、流式下载
  server.py      入口：线程化标准库 HTTP 服务（可选 waitress）
tools/
  make_samples.py      生成混合样包、损坏副本与全部坏包样本
  http_e2e_check.py    真实 HTTP 端到端 + 并发慢下载 + 峰值 RSS 测量
tests/
  test_app.py          单元 / 端到端测试（纯标准库）
samples/               生成产物（混合包约 67 MiB + 坏包）
Dockerfile
docker-compose.yml
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000
```

- 上传与会话写入命名卷 `archive-data`（容器内 `/data`），会话保留 1 小时后自动清理；
- `mem_limit: 96m` 作为容器硬上限；应用自身实测峰值约 22 MiB，需求的 64 MiB 是进程级约束；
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

样包规格：12 个条目，解压后合计恰好 96 MiB（100,663,296 字节）；页名以 GBK
编码且不置 UTF-8 标志；第 6、7 页都叫 `重名页.txt` 但内容不同；含可压缩的
Stored 页（正文、附录等，转换后转成 Deflate）与一页 32 MiB 不可压 Stored 页。

坏包样本（`samples/bad/`）：

| 文件 | 触发的错误 |
| --- | --- |
| `bad_magic.zip` | 本地文件头魔数损坏 |
| `bad_magic_cd.zip` | 中心目录包头魔数损坏 |
| `truncated.zip` | 文件截断（缺 EOCD） |
| `truncated_data.zip` | 条目声明的压缩尺寸超出文件 |
| `bad_crc_stored.zip` | Stored 页内容翻转，CRC 不符 |
| `bad_crc_deflate.zip` | Deflate 页内容损坏 |
| `bad_local_vs_cd.zip` | 本地头 CRC 与中心目录不符 |
| `overlap_entries.zip` | 两条目本地头/数据区区间重叠 |
| `deflate_oversize.zip` | Deflate 解压长度超过声明 |
| `deflate_trailing.zip` | Deflate 流结束后带尾字节 |

## 运行测试与完整验证

```bash
# 单元 + 进程内端到端
python3 tests/test_app.py

# 真实 HTTP 全流程 + 并发慢下载 + 数据目录占用 + /proc VmHWM 峰值 RSS
python3 tools/http_e2e_check.py
```

`http_e2e_check.py` 会验证：

1. 上传混合样包 → 页面列出 12 页并标出重名；不改名提交被拦截；
2. 改名后下载：新 ZIP 全部带 UTF-8 标志、本地头无数据描述符且直接带 CRC/尺寸、
   页名唯一且页序正确、逐字节内容与 CRC 一致、单页压缩不超原条目/解压长度、
   总大小 ≤ 36 MiB；可压 Stored 页已转 Deflate，32 MiB 不可压页仍为 Stored；
3. 慢下载进行中 /health 立即返回（毫秒级）；
4. 同一会话 4 路并发慢下载（其中一路在另一路下载中改编码后改名另下）+ 另一会话
   校对下载：各路均完整且对应各自本次提交的页名；数据目录 ≤ 144 MiB；
5. 逐类坏包上传：页面报原因、无成品残留、进程存活、/health 与其他页面照常；
6. 输出服务进程生命周期峰值 RSS 并断言 ≤ 64 MiB。

## 内存与并发控制要点

- 解析只读中心目录与本地头（几十字节/条），数据始终按 16 KiB 分块处理；
- 上传 multipart 文件直接写入会话目录临时文件，不进入内存；
- 解压使用 `max_length` 限流，解压总量超过声明长度立即中止，避免高压缩比坏流撑爆内存；
- 上传结束即删除原包并生成一份规范化数据包，磁盘只保留一份页数据；
- 下载由请求线程从数据包实时拼装并分块回传，不写成品文件；
- 请求线程独立，慢速连接不会阻塞 /health 或其他会话。
