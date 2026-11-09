# 网络限速重构（Shared Token Bucket Throttling）

- Status: Implemented
- 更新时间: 2026-11-09
- 范围: `network_inspection_addon.py`、`requirements.txt`、`README.md`

## 背景与目标

当前限速按每个 flow 独立计算 `sleep(bytes / throughput)`（`NetworkConditions.delay_for_*`），存在：

1. 并发请求各自结算，聚合带宽随并发数放大（无共享额度）；
2. `latency` 只在请求方向计入且与吞吐叠加，语义与 Chrome 不一致；
3. `Network.emulateNetworkConditionsByRule` 的 `urlPattern` 不生效，非全匹配规则被静默忽略；
4. `Network.overrideNetworkState` 只存值不生效（死代码）。

目标（对齐 Chromium `services/network/throttling/` 的共享 interceptor 模型）：

- 同一条件组的全部 flow 共享上传/下载令牌桶，聚合速率 = 配置吞吐；
- `latency` 每事务一次，作用于请求开始（TTFB），下载侧不再叠加；
- `emulateNetworkConditionsByRule` 按 `urlPattern` 首个匹配生效，同条件多规则共享同一桶；
- 移除 `Network.overrideNetworkState`。

## 非目标

- 不做真·流式 pacing：mitmproxy 的 `Message.stream` 为同步回调（9.0.1 与最新 main 均如此），addon 无法按时间延迟数据块；改为在 `request`/`response` 钩子中按桶等待（mitmproxy 在钩子返回后才向客户端发送 body，客户端感知时间仍真实）。
- 不实现 `packetLoss/packetQueueing/packetReordering/packetReplication`，`connectionType` 忽略。
- 不新增测试套件（仓库无测试，遵循 AGENTS.md 手动验证约定）。

## 接口与行为规格

### CDP 命令

- `Network.emulateNetworkConditions`：解析 `latency`、`downloadThroughput`、`uploadThroughput`、`connectionType`；`offline=true` 走全局离线分支；条件不活跃（全 0）时默认条件置 `None`。
- `Network.emulateNetworkConditionsByRule`：整体替换规则表；每条规则生成 `network-rule-<seq>` 作为 `ruleIds` 返回；`urlPattern` 为 `None`/`""`/`"*"` 视为全匹配，否则用 `URLPattern(...).test(url)` 匹配；请求 URL 取 `flow.request.pretty_url`；无规则命中回退默认条件；`offline=true` 全局离线。任一命令调用后清空策略注册表（重置桶）。
- `Network.overrideNetworkState`：移除处理分支。
- 离线分支（全局 `offline`）：`request` 钩子短路，返回 503 并发出 `Network.loadingFailed`（`net::ERR_INTERNET_DISCONNECTED`），行为与现状一致。

### 内部结构（`network_inspection_addon.py`）

- `TokenBucket(rate)`：`rate<=0` 不限速；`tokens` 从 0 起按 `time.monotonic()` 连续补液、不设上限（对齐 Chrome 从条件生效时刻累计额度）；`acquire(n)` 异步等待直至余额足够。跨任务共享，聚合消费速率 = `rate`。
- `ThrottlePolicy(conditions)`：`latency_ms` + upload/download 各一 `TokenBucket`；`wait_for_request(n)` = `sleep(latency_ms/1000)` + `upload.acquire(n)`；`wait_for_download(n)` = `download.acquire(n)`。
- `NetworkConditions` 收窄为只读值对象：`latency`、`download_throughput`、`upload_throughput`、`connection_type`；保留 `from_cdp_params`；新增 `is_active()`；删除 `offline` 字段与 `delay_for_*`。离线状态提升到桥层 `self.offline`。
- 策略注册表 `_policies`：以 `(latency, download_throughput, upload_throughput)` 元组去重，同条件共享同一 `ThrottlePolicy`（桶）。
- 桥层字段替换：`network_conditions` → `default_conditions`；删除 `network_state`；保留 `network_rule_seq`。

## 测试与验收

- `python3 -m py_compile network_inspection_addon.py`。
- `pip install -r requirements.txt`（新增 `urlpattern>=0.3`）。
- 手动（遵循 AGENTS.md）：`mitmdump -s network_inspection_addon.py` + `chrome://inspect/#devices`：
  - Fast 3G 单资源下载：耗时 ≈ `bytes/180KB/s`，TTFB 含 latency；
  - 并发多资源：整体耗时 ≈ `总字节/throughput`（核心回归项）；
  - ByRule 仅匹配 URL 被限速，其余透传；同条件规则共享桶；
  - offline → `ERR_INTERNET_DISCONNECTED`；
  - `getResponseBody` 对 ≤5MB body 返回缓存；HTTP/HTTPS 各覆盖一次。

## 假设

- 维持 `mitmproxy>=9.0`（当前 9.0.1）与 `aiohttp>=3.9`；body 仍全量缓冲，内存特性与现状一致。
- 新增运行时依赖 `urlpattern>=0.3`（PyPI 提供 cp39 wheel，`requires_python>=3.9`）。
- 误落盘的未跟踪文件 `chromium_controller.cc`（调研产物）随本次清理删除。

## 变更记录

- 2026-11-09 Initial：方案定稿并归档；同日完成实现与本地验证（py_compile、mitmdump 启动、令牌桶/规则冒烟测试）。
