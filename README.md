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
`POST /api/codec`、`GET /api/sample`、`GET /api/health`。

样例端：`GET /api/state`、`POST /api/trigger`、
`POST /api/tracks/{audio|video}/delays`（`send_skew_ms` / `link_delay_ms` /
`rtcp_delay_ms` / `sr_period_ms`）、`POST /api/switch-codec`。

## 测试

```bash
python3 -m pytest tests -q          # 协议解析、回绕换算、暂估、SSRC 排除
bash scripts/smoke.sh               # 本机起两端跑一轮，打印三项指标
```

无 Docker 时可用等价方式本机试跑：

```bash
DIAG_HOST=127.0.0.1 python3 -m uvicorn diag.sample_app:build_app --factory --host 127.0.0.1 --port 8100 &
SAMPLE_URL=http://127.0.0.1:8100 python3 -m uvicorn diag.app:build_app --factory --host 127.0.0.1 --port 8200 &
```

## 已知限制

- 本环境无 Docker，Compose 仅做了 YAML 结构校验，未实际 `docker compose up`；
  等价的本机双进程路径已实测（见下）。
- 到达时刻依赖诊断端单机 `monotonic` 时钟，只比较两路相对差，未做跨机时钟同步。
- 暂估按标称时钟率外推，若发送端时钟本身漂移，暂估误差会随时间累积；夹逼到报告后自动改为实测。
- SSRC 排除表按“历史音频 SSRC”累积，长时间运行会缓慢增长；当前未设上限清理。
- 未实现 RTCP 复合包里的 RR/SDES 解析（只取 SR），也不校验 SR 的 NTP 单调性。

## 实测记录（2026-12-05，本机双进程）

| 场景 | send_diff | arrival_diff | offset | 状态 |
| --- | --- | --- | --- | --- |
| 默认演示（音频早 60ms，视频链路晚 40ms） | −60.7 ms | −101.1 ms | −40.4 ms | measured（两路夹逼） |
| 仅链路差（音频链路 +80ms，发出时差 0） | −0.0 ms | +80.1 ms | +80.1 ms | measured |
| SR 同侧单报告 | — | — | — | provisional（标称外推） |
| 音频无报告 | — | — | — | undetermined（缺项：音频） |
| 切 AAC + 换 SSRC，旧源迟到 | 新源实测 | — | — | 旧 SSRC 6 个包/报告被拒 |

补算验证：触发后 0.35 s 两路均为暂估，1.15 s 收到第二份报告后自动改为夹逼实测。

