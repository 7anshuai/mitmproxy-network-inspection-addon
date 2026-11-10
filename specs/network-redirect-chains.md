# Phase 1：重定向链（Redirect Chains）

- Status: Implemented
- 更新时间: 2026-11-10
- 范围: `network_inspection_addon.py`、`README.md`
- Roadmap: Phase 1

## 背景与目标

mitmproxy 不跟随重定向：3xx 透传给客户端，跟随请求是独立 flow。将 3xx（301/302/303/307/308，含 `Location`）建模为 Chrome 语义的重定向链——3xx 不视为独立完成请求，而是同一条请求记录内部以 `requestWillBeSent`（`redirectResponse`/`redirectHasExtraInfo`）+ `requestWillBeSentExtraInfo`（`redirectHeaders`）呈现。关联策略：**URL+窗口**——`Location` 经 `urljoin` 解析（去 fragment）后与后续 flow URL 精确匹配，30s 窗口内有效。

## 行为规格

- 常量：`REDIRECT_WINDOW_SECONDS = 30`、`REDIRECT_STATUSES = {301, 302, 303, 307, 308}`；`PendingRedirect` 记录（request_id、原 URL、解析后 Location、3xx 响应字段与 `timing`、headers、encodedDataLength、完整 `responseReceived` 参数字典、过期时间）；桥层 `_pending_redirects: dict[str, PendingRedirect]`（键 = 解析后 Location）。
- `response()`：命中 3xx+`Location` 时仍 emit `responseReceivedExtraInfo`（3xx 状态/头），注册 `PendingRedirect` 并推迟 `responseReceived`/`dataReceived`/`loadingFinished`；其余（连接复用跟踪、缓存、时机快照）照常。304 或无 `Location` 的 3xx 走普通路径不变。
- `request()`：入口先 `prune_expired_redirects()`（对过期条目以**原始时间戳**补发 `responseReceived`+`loadingFinished` 收尾）；新 flow URL（`strip_fragment`）命中挂起表时——复用原 request_id，发重定向版 `requestWillBeSent`（含 `redirectResponse`：url/status/statusText/headers/mimeType/encodedDataLength/`timing`/securityState，`redirectHasExtraInfo: True`，`initiator: {type: "redirect"}`）+ 重定向版 `requestWillBeSentExtraInfo`（含 `redirectHeaders`），随后走通用尾部（缓存禁用、offline 分支、latency+上传 pacing、`cdp_send_end`）；未命中则维持现状（新 request_id + 普通事件）。
- 重定向事件与普通事件的 `loaderId`/`frameId` 一致；`emit_data_received` 对 3xx 不调用。

## 测试与验收

- `python3 -m py_compile network_inspection_addon.py`；mitmdump 启动加载检查。
- 本地冒烟（不入库）：302+相对 `Location` 注册后不立即结案；同 URL 跟随 flow 复用 request_id 且事件含 `redirectResponse`(302/headers/timing) 与 `redirectHeaders`、`initiator=redirect`；pop 一次后同 URL 走普通路径；过期条目补发 `responseReceived`+`loadingFinished` 且使用原始时间戳；`strip_fragment` 正确。
- Chrome 手动（AGENTS.md）：访问 302 重定向 URL——Requests 面板单行出现 Redirect 段与最终请求；二次跳转链（A→B→C）成立；HTTP/HTTPS 各覆盖一次；304/无 Location 3xx 保持普通条目。

## 假设

- 每个 `Location` 仅保留一条挂起记录（重复注册覆盖旧记录，并发同 URL 重定向精度不保证）。
- 方法变更（POST→GET）由客户端浏览器完成，我们只呈现观测方法。
- 范围外：meta refresh/JS 重定向；重定向段毫秒级精度依赖提供的 3xx `timing`。

## 变更记录

- 2026-11-10 Initial：定稿并实现。
