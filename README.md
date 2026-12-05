# 演播室打板诊断（RTP / RTCP）

判断音画偏差发生在**发出时**还是**传输途中**：一轮测量同时打板音频与视频，
诊断端从两路 RTP marker 包与 RTCP Sender Report（SR）反推算术，给出

| 指标 | 含义 |
| --- | --- |
| 发送时差 `send_diff` | 音频相对视频的**真实发出**时刻差（来自两路各自的 RTP 时间轴 + 同一 NTP 时基） |
| 到达时差 `arrival_diff` | 两路 marker 包到达诊断端 monotonic 时钟的时刻差 |
| `offset` | `arrival_diff − send_diff`，即**传输途中**引入的偏差 |

`offset` 接近 0 → 偏差源自发送端；`offset` 与 `arrival_diff` 同向显著 →
偏差主要出在链路上。

## 视频 RTCP 探针：回报耗时拆分（链路 vs 诊断端）

针对“视频回报迟迟不到”，打板页新增**一轮 SR→RR 探针试测**，把每个探针的
往返耗时拆成两段：

| 量 | 来源 | 含义 |
| --- | --- | --- |
| 总往返 `rtt_total` | 样例端 `monotonic`（发 SR → 收 RR） | 链路往返 + 诊断端应答等待 |
| 回报等待 `dlsr` | RR 报告块 DLSR（诊断端 `monotonic`：收 SR → 发 RR） | **花在诊断端**的时间 |
| 净 RTT `net_rtt` | `rtt_total − dlsr` | **花在链路上**的往返耗时（含少量处理/量化残差） |

流程与协议要点：

1. 打板页「视频 RTCP 探针」面板可设**每包回报时限**（默认 1000 ms）与
   **首探针回报额外延迟**（默认 0 ms，可模拟诊断端排队/处理慢），点击
   「发起 6 个 SR 探针」。
2. 诊断端生成一个与音视频轨道不同的**独立 SSRC** 并先注册应答会话，再通知
   样例端；样例端用该 SSRC 向**原视频 RTCP 口（5007）**发 **6 个 SR 探针**，
   发送窗口 **最多 3 个在途**（信号量在探针匹配 RR 或超时定稿后释放）。
3. 诊断端 UDP 接收器在进入打板轮次前先按 SSRC 分流探针 SR，**逐个经同一
   RTCP socket 回 UDP RR**（RC=1，32 字节）：`LSR` 原样引用所收 SR 的
   NTP 中间 32 位（`(ntp>>16)&0xFFFFFFFF`，单位 1/65536 s），`DLSR`
   用本端单调钟测量“收 SR→发 RR”的实际等待（含首探针额外延迟）。
4. 样例端按 RR 报告块的**源 SSRC + LSR** 找回对应探针（一轮内 LSR 保证
   唯一），计算 `净 RTT = 本端总往返 − DLSR`。
5. 每条探针独立结算、网页逐条出数（发出墙上时刻 + T+ 偏移、状态、总 RTT、
   DLSR、净 RTT）；**后发先回也立即出数**。
6. 时限从**各探针自己的发出时刻**起算；到期无匹配 RR 记 `timeout` 定稿。
   定稿后到达的 RR 只计 `late`（超时后迟到）或 `duplicate`（已回复后重复），
   **绝不改写**已结算记录；页面汇总计数并保留事件流。
7. 探针与打板共用 5007 端口但 SSRC 不同、路径独立：探针 SR 不进入打板轮次
   的 SSRC 锁定/时间窗，打板测量可同时照常进行（已实测，见下）。

接口：诊断端 `POST /api/probe/start`、`GET /api/probe/state`（合并样例端
结算状态与诊断端应答器实测）；样例端 `POST /api/probe/run`、
`GET /api/probe/state`。探针目标默认沿用 `DIAG_HOST` / `VIDEO_RTCP_PORT`，
可用 `PROBE_TARGET_HOST` / `PROBE_TARGET_PORT` 覆盖；`PROBE_LINK_DELAY_MS`
可给探针 SR 路径加模拟单向链路延迟（Compose 默认 15 ms）。

## 运行

需要 Docker Compose：

```bash
docker compose up --build
```

- 诊断页：<http://localhost:8200/>
- 样例媒体端：<http://localhost:8100/>

诊断端监听 `5004/5005`（音频 RTP/RTCP）与 `5006/5007`（视频 RTP/RTCP），
样例端向 `diag:5004-5007` 发包。`docker-compose.yml` 已各自独立配置两路的
发出时差、RTP 链路延迟与 SR 延迟。

## 测量流程

1. 页面上「发起打板测量」，可设等待时限（默认 1100 ms），诊断端同时请求样例端发一组 marker 包。
2. 诊断端按端口分派 RTP / RTCP；**只有 marker=1 的 RTP 包**进入测量。
3. 每路轨道用**夹住 marker RTP 时间戳**的两份 SR 做 RTP→NTP 线性插值，
   得到 marker 的真实发送时刻。音频 48 kHz、视频 90 kHz，两路 SR 共用 NTP 时基，
   因此发送时差可直接相减。
4. 32 位时间戳回绕用模差 `(a - b) & 0xFFFFFFFF` 处理，跨回绕照算（见
   `tests/test_measurement.py::test_interpolated_across_32bit_wrap`）。
5. 时限内缺报告会在收到后**自动补算**；只有一份报告（或两份都在 marker 同侧）时
   按标称时钟率外推，标为**暂估**。
6. 到点仍缺报告/标记 → 轨道名列出，整体状态**测量未定**，三项指标显示 `—`。

### 切源

切换音频编码器时可选同时更换 SSRC，并可用「切源同时换 SSRC」。

- 切源重测会新建一轮，把**本轮以及历史出现过的音频 SSRC** 放进排除表；
  同轮锁定的音频 SSRC 之外的所有包/报告一律拒收，计数显示在页面。
- 样例端默认保留旧 SSRC 两轮打板的迟到包与 SR，用于验证排除确实生效。

## 时间模型（样例端）

`send_skew_ms` 真正推迟报文**离场**：RTP 时间戳与 SR 的 NTP 都在离场时刻生成，
所以它体现在 `send_diff`。`link_delay_ms` / `rtcp_delay_ms` 只推迟到达，
不改变 SR 里的 NTP，因此体现在 `offset`。默认演示值：
音频比视频早 60 ms 发出（`send_diff ≈ −60 ms`），视频链路比音频晚 40 ms
（`arrival_diff ≈ −100 ms`，`offset ≈ −40 ms`）。

## 接口

诊断端：`GET /api/state`、`POST /api/rounds`、`POST /api/rounds/current/finalize`、
`POST /api/codec`、`GET /api/sample`、`GET /api/health`；
探针：`POST /api/probe/start`（`timeout_ms` / `first_delay_ms`）、
`GET /api/probe/state`（样例结算 + 诊断端应答快照）。

样例端：`GET /api/state`、`POST /api/trigger`、
`POST /api/tracks/{audio|video}/delays`（`send_skew_ms` / `link_delay_ms` /
`rtcp_delay_ms` / `sr_period_ms`）、`POST /api/switch-codec`；
探针：`POST /api/probe/run`（`run_id` / `ssrc` / `count=6` /
`max_inflight=3` / `timeout_ms`）、`GET /api/probe/state`。

## 测试

```bash
python3 -m pytest tests -q          # 协议解析、回绕换算、暂估、SSRC 排除、探针结算
bash scripts/smoke.sh              # 本机起两端跑一轮打板，打印三项指标
bash scripts/probe_smoke.sh        # 本机起两端跑探针三场景（全回报/首延迟、超时+迟到、与打板并行）
```

`tests/test_probe.py` 共 12 个用例：RR 线格式与复合包解析、LSR/DLSR 单位
换算、逆序回报按 (SSRC,LSR) 匹配并扣 DLSR、超时定稿与迟到/重复不改写、
错误 SSRC/LSR 计数、3 在途窗口与补发、突发 LSR 唯一性、应答器 DLSR 实测
与首探针延迟，以及两组真实 UDP 回环集成（6 探针全结算、首延迟造成超时+
迟到）。

无 Docker 时可用等价方式本机试跑：

```bash
DIAG_HOST=127.0.0.1 python3 -m uvicorn diag.sample_app:build_app --factory --host 127.0.0.1 --port 8100 &
SAMPLE_URL=http://127.0.0.1:8100 python3 -m uvicorn diag.app:build_app --factory --host 127.0.0.1 --port 8200 &
```

## 已知限制

- 本交付沙箱内**没有 Docker / Compose 运行时**（无 `docker`/`podman` 二进制、
  无 sudo），因此未能在此实际执行 `docker compose up`；已做 Compose YAML 与
  服务/端口/环境变量结构校验，并用与 Compose 完全相同的 uvicorn 命令在本机
  双进程路径实测全部功能（见下「实测记录」）。在装有 Docker 的环境执行
  `docker compose up --build` 即可复现（镜像依赖未变，新增模块随 `COPY diag`
  一并入镜）。
- 到达时刻依赖诊断端单机 `monotonic` 时钟，只比较两路相对差，未做跨机时钟同步；
  探针的净 RTT 是样例端时长减去诊断端时长，同机/同内核时精度足够，跨机部署
  时两端时钟速率差异会成为小残差。
- 暂估按标称时钟率外推，若发送端时钟本身漂移，暂估误差会随时间累积；夹逼到报告后自动改为实测。
- SSRC 排除表按“历史音频 SSRC”累积，长时间运行会缓慢增长；当前未设上限清理。
- 未实现 RTCP 复合包里的 RR/SDES 解析（打板路径只取 SR），也不校验 SR 的 NTP 单调性。
- 探针 RR 每探针只发一个 RC=1 报告块，不做 RTCP 重传；正常路径每个 SR 恰好
  一个 RR，重复/迟到只可能来自网络重复或超时后的迟到，结算保护已覆盖。
- 探针面板用 300 ms 轮询（发起后另有 6 次 250 ms 快刷），不是 WebSocket 推送。
- 样例端保留最近 10 轮探针、诊断端保留最近 16 个应答会话用于状态/迟到路由，
  每轮仅 6 条记录，内存占用很小但未做持久化。

## 实测记录（2026-12-05，本机双进程 / pytest）

### 自动化测试

`python3 -m pytest tests -q` → **25 passed**（原有 13 + 探针新增 12）。
`node --check` 校验打板页内联脚本语法；并用 Node 沙箱加载真实内联
`renderProbe`、喂入 E2E 捕获的 JSON 夹具（全回报+首延迟、超时+迟到两形），
渲染断言全部通过。

### 探针端到端（`scripts/probe_smoke.sh`，本机双进程，UDP 临时/固定端口）

场景 A：`timeout_ms=1500, first_delay_ms=250`，无模拟链路延迟，6/6 回报：

| # | 发出 T+ | 总 RTT ms | DLSR ms | 净 RTT ms |
| --- | --- | --- | --- | --- |
| 1（首个收到，被加延迟） | +0.5 | 252.134 | 251.236 | **0.898** |
| 2 | +0.6 | 0.795 | 0.015 | 0.779 |
| 3 | +0.7 | 0.806 | 0.000 | 0.806 |
| 4 | +1.6 | 0.466 | 0.015 | 0.451 |
| 5 | +1.7 | 0.473 | 0.015 | 0.458 |
| 6 | +2.2 | 0.163 | 0.015 | 0.147 |

首探针的 250 ms 诊断端等待被 DLSR 准确记录并扣除，净 RTT 回到回环链路
亚毫秒级；发送时刻显示前 3 个在 +0.5~0.7 ms、槽位释放后 4~6 个在
+1.6~2.2 ms 补发，符合「最多 3 在途」。

场景 B：`timeout_ms=250, first_delay_ms=1200` → 5 个立即回报（净 RTT
0.22~0.66 ms），#1 在 250 ms 记超时定稿；1200 ms 的延迟 RR 到达后记
`late=1`，再次轮询冻结比对确认状态/RTT/净 RTT 均未改写。

链路拆分验证：`PROBE_LINK_DELAY_MS=20` 重跑场景 A，6 条净 RTT 全部落在
**20.28~20.56 ms**；首探针总 RTT 270.916 = DLSR 250.381 + 链路 ~20.5 +
回环残差 ~0.0，三段闭合。窗口补发时间相应变为 +0.4（#1-3）、+21.1（#4-5）、
+41.5（#6）。

场景 C（探针与打板并行）：探针跑完后发起打板，状态 `measured`，
`send_diff=-60.154 ms / arrival_diff=-99.372 ms / offset=-39.218 ms`，
音频 `0xA0000001`、视频 `0xB0000001` 各收 4 份报告，`rejected_packets`
两路均为 0；诊断端 `hub_stats.probe_sr=6` 证明 6 个探针 SR 全部走探针路径。

默认端口等价 Compose 命令双进程（8100/8200，UDP 5004-5007）另测一轮
`first_delay=180`：首探针 RTT 181.43 / DLSR 180.725 / 净 0.705 ms，
其余净 0.384~0.732 ms；同栈随后打板仍 `measured`
（−59.644 / −100.17 / −40.526 ms）。原 `scripts/smoke.sh` 回归通过
（−59.927 / −100.454 / −40.527 ms，与历史记录一致）。

### 历史打板实测记录（2026-12-05，本机双进程）

| 场景 | send_diff | arrival_diff | offset | 状态 |
| --- | --- | --- | --- | --- |
| 默认演示（音频早 60ms，视频链路晚 40ms） | −60.7 ms | −101.1 ms | −40.4 ms | measured（两路夹逼） |
| 仅链路差（音频链路 +80ms，发出时差 0） | −0.0 ms | +80.1 ms | +80.1 ms | measured |
| SR 同侧单报告 | — | — | — | provisional（标称外推） |
| 音频无报告 | — | — | — | undetermined（缺项：音频） |
| 切 AAC + 换 SSRC，旧源迟到 | 新源实测 | — | — | 旧 SSRC 6 个包/报告被拒 |

补算验证：触发后 0.35 s 两路均为暂估，1.15 s 收到第二份报告后自动改为夹逼实测。

## 本次交付清单（2026-12-05）

### 实现内容

- **新增 `diag/protocol.py` RR 能力**：`make_rtcp_rr`（RC=1、32 字节标准 RR）、
  `parse_rtcp_receiver_reports`（复合包遍历）、`lsr_from_ntp` /
  `dlr_from_elapsed_ns` / `dlr_to_ms`（RFC 3550 的 1/65536 s 单位）。
- **新增 `diag/probe.py`（样例端）**：`ProbeRun` / `ProbeRecord` 负责 6 探针
  调度、`asyncio.Semaphore(3)` 发送窗口、按 `(SSRC, LSR)` 匹配、monotonic
  总往返减 DLSR、每探针独立超时定稿、迟到/重复/未匹配计数且不可改写、快照与
  事件流；`ProbeService` 持有独立 UDP socket 收 RR 并按源 SSRC 路由到历史轮次。
- **新增 `diag/probe_responder.py`（诊断端）**：`ProbeResponder` 按探针 SSRC
  注册会话，在原视频 RTCP socket 上逐个回 RR，LSR 原样回引、DLSR 包裹
  “收 SR→发 RR” monotonic 区间；首个收到的探针可加配置延迟（延迟计入 DLSR）。
- **改造 `diag/receiver.py`**：`DatagramProtocol` 保存 transport 并在回调入口
  打时间戳；`ingest` 先做探针分流（仅 video RTCP），未命中再走原打板流程；
  支持 `port=0` 每通道独立临时端口；统计兼容标量计数器。
- **改造 `diag/app.py` / `diag/sample_app.py`**：新增 `POST /api/probe/start`、
  `GET /api/probe/state`（诊断端，先注册 SSRC 再通知样例端，消除首包竞态）与
  样例端 `POST /api/probe/run`、`GET /api/probe/state`；请求参数校验
  （时限/延迟 100~10000 ms）。
- **改造 `diag/static/index.html`（打板页）**：新增探针面板（时限、首延迟输入、
  发起按钮、汇总计数、7 列逐条表格、事件流、状态药丸），300 ms 轮询 + 发起后
  快刷；复用原有深色样式与 `api()` 封装；顺手清理了原页面一个多余的 `</section>`。
- **`docker-compose.yml`**：新增样例端 `PROBE_LINK_DELAY_MS=15` 演示变量；
  无新端口、无新服务、无新依赖，Dockerfile 无需改动（新模块随 `COPY diag` 入镜）。
- **新增 `tests/test_probe.py`（12 用例）与 `scripts/probe_smoke.sh`（三场景
  端到端断言）**；README 补充探针章节、接口、测试与实测记录。

### 交付前核对

- `python3 -m pytest tests -q`：**25 passed**（原 13 无回归 + 新 12）。
- `bash scripts/smoke.sh`：打板三指标与历史基线一致（−59.9 / −100.5 / −40.5 ms）。
- `bash scripts/probe_smoke.sh`：场景 A/B/C 全部断言通过（含 `PROBE_LINK_DELAY_MS=20`
  变体）；默认端口等价 Compose 命令双进程手工复验通过。
- `node --check` 内联脚本通过；Node 沙箱用真实 API 夹具验证 `renderProbe` 两种
  数据形态；JS 引用的全部元素 ID 在页面中存在；HTML 标签配平。
- 逐文件 `git show HEAD:<file>` 与工作区 diff 复核改动范围；`docker-compose.yml`
  通过 PyYAML 解析与服务/端口/环境变量结构断言。

### 未完成 / 受限项

- 本沙箱无 Docker 运行时且无 root，**未实际执行 `docker compose up --build`**；
  Compose 路径以 YAML/结构校验 + 相同 uvicorn 命令的本机双进程实测替代。
  建议在有 Docker 的环境首跑一次 `docker compose up --build` 并在网页点一次
  探针与打板做最终确认。
- 未做真实浏览器点击自动化（环境无浏览器）；前端经语法检查、ID 核对与
  夹具驱动的渲染沙箱验证，但未在真实浏览器中人工点按。
- 探针链路延迟模拟只作用于样例端 SR 出口（`PROBE_LINK_DELAY_MS`），RR 回程
  未单独加延迟；跨机时钟同步、RR 复合包/重传、探针历史上限清理等见「已知限制」。

