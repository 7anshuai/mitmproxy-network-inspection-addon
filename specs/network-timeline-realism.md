# 时间线真实化（Network.dataReceived + response.timing）

- Status: Implemented
- 更新时间: 2026-11-09
- 范围: `network_inspection_addon.py`、`README.md`
- Roadmap: docs/roadmap.md（规划）→ Phase 0

## 背景与目标

当前瀑布图只有 `requestWillBeSent` / `responseReceived` / `loadingFinished`，没有内容下载段与 Request Timing 数据。目标：让 DevTools 瀑布图呈现「真实限速管道」的时序——响应头先到（TTFB = latency），body 按共享令牌桶节奏分块下发（内容下载段 = B/R），`loadingFinished` 收尾。

语义（已确认）：**限速模型时序**。时间线刻画节流后的交付计划；因 mitmproxy addon API 无法物理分块推送给客户端，客户端实际仍在钩子返回后一次性收到 body，这一近似在 README 中如实注明。

## 行为规格

- 新增常量 `DATA_CHUNK_SIZE = 64 * 1024`。
- `request(flow)`：记录 `flow.metadata["cdp_request_time"]`（钩子入口 monotonic）与 `["cdp_send_end"]`（latency+上传等待结束后）；`requestWillBeSentExtraInfo.connectTiming.requestTime` 使用 `cdp_request_time`。
- `response(flow)`：移除整包 download 等待；先记 `receive_headers_start` 并立即 emit `responseReceivedExtraInfo` / `responseReceived`（`response.timing` 填充 `requestTime`/`sendStart`/`sendEnd`/`receiveHeadersStart`/`receiveHeadersEnd` 与连接阶段字段，`workerStart/workerReady` 为 -1），随后按块循环 `await download.acquire(chunk)` 并逐块 emit `Network.dataReceived{requestId, timestamp, dataLength, encodedDataLength}`（chunk = min(剩余, 64KB)，encoded ≈ data），最后 `loadingFinished`。
- 连接阶段（connect/SSL）：首个建立该上游连接的 flow 报告连接时序——`timestamp_start`→`connectStart`、`timestamp_tcp_setup`→`connectEnd`、`timestamp_tls_setup`→`sslEnd`（`sslStart=connectEnd`）；复用连接的 flow 置 `response.connectionReused=true` 且连接/SSL 段为 0。mitmproxy 时间戳为墙钟（`time.time()`），用 `wall_offset = time.time() - time.monotonic()` 换算到事件单调钟，并夹取 `>= requestTime`。
- DNS：mitmproxy 不记录独立 DNS 时序（源码 TODO 注明 UDP/DNS 解析未跟踪），`dnsStart/dnsEnd` 置为 `connectStart`（0 宽段）。
- 无限速策略：同块循环但不等待；零字节响应：不发 `dataReceived`。
- 删除 `ThrottlePolicy.wait_for_download`；分块直接复用 `TokenBucket.acquire`，聚合语义不变（各块之和 = body 总长）。
- 其余（body 缓存 ≤5MB、offline/error 路径、事件顺序）保持不变。

## 测试与验收

- `python3 -m py_compile network_inspection_addon.py`；mitmdump 启动加载。
- 本地冒烟（不入库）：零字节无事件；200KB → 4 块（64K×3+8K）即时；256KB @64KB/s → 4 块摊开 ≈4s 且 acquire 总和 = 总长。
- Chrome 手动（AGENTS.md）：Fast 3G 下载大文件 → 瀑布图出现横向 Content Download 段（≈ bytes/180KB/s）、RequestTimingView 有 Request sent / Waiting (TTFB) / Content Download 行；并发多资源聚合限速仍生效；不限速无额外延迟；getResponseBody 可用。

## 假设与默认值

- DNS 时序不可观测（mitmproxy 未记录），显示为 0 宽段；连接/SSL 由墙钟换算到单调钟，假设两钟速率一致（NTP 步进误差可忽略）。
- `encodedDataLength` 按块近似等于 `dataLength`。
- 每 ≤5MB 响应最多约 80 个 `dataReceived`，开销可接受；不做流式推送。

## 变更记录

- 2026-11-09 Initial：定稿并实现。
- 2026-11-09 补充：连接/SSL 时序（含连接复用检测 `connectionReused`）与 DNS 0 宽段。
