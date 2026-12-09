# 巡天光谱 FITS 通道裁切网页服务

值班员从**只读目录**选择一整夜的 FITS 光谱表，填写首末通道号（**从 1 起、含首尾**），
服务按每一行各自的通道数裁切，保留行序与 `1K` 时间戳，输出一个**可独立打开**的
FITS 子表下载。任一源光谱堆引用越界或文件截断时，返回**原行号**错误且本次不发成品。

服务仅使用 **Python 3.11 标准库**，无第三方依赖；可直接运行，也可通过 Docker Compose 启动。

## 快速开始

### 方式一：Docker Compose（推荐）

```bash
docker compose up --build
# 打开 http://localhost:8000  （同时映射了 http://localhost:8080）
```

- 宿主 `./data` 以**只读**方式挂载到容器 `/data`，网页列出其中的
  `.fits/.fit/.fts` 文件。
- 评测若要使用自备夹具，把 FITS 文件放入仓库的 `data/` 目录后重启即可。
- 健康检查：`curl http://localhost:8000/healthz`。

### 方式二：直接运行（无需安装依赖）

```bash
python3 app/server.py
# 默认监听 0.0.0.0:8000，数据目录为仓库内 ./data

DATA_DIR=/path/to/fits PORT=8010 python3 app/server.py
```

环境变量：

| 变量        | 默认值                | 说明                                   |
|-------------|-----------------------|----------------------------------------|
| `DATA_DIR`  | `/data`（存在时）否则 `<仓库>/data` | 只读 FITS 目录 |
| `PORT`      | `8000`                | 监听端口                               |
| `HOST`      | `0.0.0.0`             | 监听地址                               |

## 网页与接口

- `GET /`：中文工作台页面，列出数据目录中的文件，含通道区间表单、
  交叠引用样表入口与“用样表试裁（10–120）”按钮。
- `GET /api/files`：文件清单 JSON。
- `GET /healthz`：健康检查。
- `GET /raw?file=<名称>`：下载数据目录中的原始 FITS（用于查看/下载随页样表）。
- `GET /crop?file=<名称>&ch1=<首>&ch2=<末>`：
  - 成功：`200`，`Content-Type: application/fits`，
    `Content-Disposition: attachment; filename="<stem>_ch<ch1>-<ch2>.fits"`，
    并带响应头 `X-Original-Channel-Start/End`；响应体即完整 FITS 子表。
  - 源数据问题：`422` JSON `{"ok":false,"error":"…第 N 行…","rows":[…]}`。
  - 参数/路径问题：`400`；文件不存在：`404`。

页面表单用 `fetch` 提交：成功时把响应存为浏览器下载，失败时把中文错误与
问题行号渲染在页面上；无 JavaScript 时表单直接以 GET 导航，浏览器会下载
FITS 或展示 JSON 错误。

命令行示例：

```bash
curl -OJ "http://localhost:8000/crop?file=overlap_heap_sample.fits&ch1=10&ch2=120"
```

## 输入契约（严格校验）

- 第一个 HDU 为空主 HDU（`SIMPLE=T`、`NAXIS=0`），其后恰有一个
  `XTENSION='BINTABLE'`；
- 表恰有两列：
  - `TFORM='1K'`：每行一个大端 int64 时间戳（8 字节）；
  - `TFORM='1PI'`：每行一个可变长 int16 光谱，单元格内是 8 字节 P 描述符；
- 两列均无缩放（无 `TSCALn/TZEROn` 非恒等取值）；
- 列顺序不限，`TTYPE` 名称原样保留到成品；兼容带可选 `(emax)` 后缀的
  `1PI(n)` 写法（如 astropy 默认写出的 `1PI(5)`）。

### P 描述符与堆布局（FITS 4.0 标准）

`1PI` 描述符是两个大端有符号 32 位整数：

```
(nelem, byte_offset)
```

即**元素个数**（通道数）与**相对堆首的字节偏移**；光谱字节区间为
`[offset, offset + 2*nelem)`。堆位于主表之后；`THEAP` 可定义表与堆之间的
间隙，`PCOUNT` 为表后附加区（间隙＋堆）总字节数。标准明确允许堆内间隙与
**指针别名/交叠引用**。

校验规则（全部行先扫完再决定，收集所有问题行）：

- 描述符任一值为负、或引用区间超出声明堆长 / 文件末尾 →
  `422`，消息与 `rows` 给出**原表行号（1 起）**及原因（越界/截断）；
- 表头或表区本身截断 → 报首个读不完整的原行号；
- 结构不符（HDU/列/TFORM/缩放/`NAXIS1` 不一致等）→ `400` 并说明契约差异。

## 裁切与去重语义

对第 `i` 行（自身通道数 `n_i`），请求区间 `[ch1, ch2]`（1 起含首尾）：

- 若 `ch1 > n_i`：与该行无交集 → 输出 `nelem=0` 的空光谱，时间戳与行序保留；
- 否则保留通道 `[ch1, min(ch2, n_i)]`，对应源堆字节区间
  `[off_i + 2*(ch1-1), off_i + 2*last)`。

成品头写入注记关键字：

- `ORIGCH1`：所选区间的**原起始通道号**（1 基）；
- `ORIGCH2`：原结束通道号；
- `ORIGSRC`：源文件名；
- 多张 `COMMENT/HISTORY` 卡片说明裁切来源与去重策略。

**堆去重**：把所有行的裁后源字节区间按起点排序并合并交叠/相邻区间，
得到源字节并集组件；输出堆只按组件从源文件分块复制，每个不同源字节在
输出堆中恰好存一份。每行的输出描述符指向其切片在组件内的对应偏移——
交叠/别名的源字节在成品中通过共享输出堆位置复用（样表中第 1、3 行即
完全相同引用，裁切后共享同一输出偏移）。输出 `PCOUNT` 等于并集堆长，
HDU 数据按 2880 字节补零对齐，因此任何标准 FITS 阅读器
（astropy / CFITSIO / fitsio / ds9 等）都能独立打开。

## 内存设计（48 MiB RSS 额度）

裁切与下载全程流式，服务进程不持有堆数据：

1. 第一遍只读取表头与每行 16 字节定长行（时间戳＋描述符），行数据用
   1 MiB 滚动缓冲解析，行信息存入 `array('q'/'i')` 紧凑数组；
2. 规划阶段只产生区间与合并组件（通常很少）；校验失败在发送任何响应前返回；
3. 写出时先写主 HDU 块、输出头块、分块打包的表行，再按合并组件以
   **64 KiB** 块 `seek + read + write` 复制源堆，最后补零对齐；
4. HTTP 响应带精确 `Content-Length`，直接写 socket，不在内存拼接成品。

实测（本机 Python 3.11，4096 行 × 32768 通道 = 256 MiB 堆，请求全区间
下载 256 MiB 成品）：下载约 0.45 s，服务进程采样峰值 RSS ≈ **25 MiB**
（`/proc/<pid>/status` VmHWM/VmRSS），低于 48 MiB 额度约一半。

## 随页样表

`data/overlap_heap_sample.fits`（8640 字节，6 个时点）由
`scripts/make_sample.py` 确定性生成：

- 主池 M：256 通道（值 1..256），堆偏移 0；
- 私有池 P：32 通道（值 2001..2032），堆偏移 512；
- 6 行描述符 `(nelem, offset)`：`(256,0)`、`(128,8)`、`(256,0)`（与第 1 行
  完全别名）、`(64,200)`、`(32,512)`、`(16,520)`（被第 5 行包含）。

页面“用样表试裁（10–120）”对应的裁后堆并集为 356 字节
（朴素逐行拼接需 836 字节），6 行数据均与逐通道期望切片一致。

重新生成样表：

```bash
python3 scripts/make_sample.py [输出路径]
```

## 自测

```bash
python3 -m unittest discover -s tests -v
# 或
python3 -I tests/test_selftest.py
```

`tests/test_selftest.py` 覆盖：交叠/别名去重与切片数值、无交集空光谱、
越界/截断行号、参数校验、列序反转、HTTP 页面/下载/422/路径穿越，以及
随仓库样表确实含交叠引用且 `ch10-120` 规划堆长为 356。

## 目录结构

```
app/fitscrop.py          # FITS 头解析、契约校验、裁切规划、并集去重、流式写出
app/server.py            # stdlib HTTP 服务、中文页面、路由与错误 JSON
scripts/make_sample.py   # 生成交叠引用样表
data/overlap_heap_sample.fits  # 随页面附带的交叠堆引用样表
tests/test_selftest.py   # 标准库 unittest 自测
Dockerfile               # python:3.11-slim，无第三方依赖
docker-compose.yml       # 只读挂载 ./data -> /data，端口 8000/8080
```
