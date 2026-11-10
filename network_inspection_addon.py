"""mitmproxy addon that exposes captured HTTP flows as a Chrome DevTools target.

Run:
    mitmdump -s network_inspection_addon.py

Then add 127.0.0.1:9229 in chrome://inspect/#devices.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
import uuid
from typing import Any
from urllib.parse import urljoin

from aiohttp import web, WSMsgType
from mitmproxy import ctx, http
from urlpattern import URLPattern


CDP_HOST = "127.0.0.1"
CDP_PORT = 9229
BODY_LIMIT = 5_000_000
DATA_CHUNK_SIZE = 64 * 1024
REDIRECT_WINDOW_SECONDS = 30
REDIRECT_STATUSES = {301, 302, 303, 307, 308}
CACHE_BYPASS_HEADERS = (
    "if-match",
    "if-modified-since",
    "if-none-match",
    "if-range",
    "if-unmodified-since",
)
OFFLINE_ERROR_TEXT = "net::ERR_INTERNET_DISCONNECTED"


class TokenBucket:
    """Aggregate bandwidth limiter shared by every flow using the same conditions.

    Tokens refill continuously at ``rate`` bytes per second from bucket creation,
    mirroring Chromium's tick-based interceptor (accumulated grants are not reset
    by idle time). A rate of zero or less disables throttling.
    """

    def __init__(self, rate: float) -> None:
        self.rate = rate
        self.tokens = 0.0
        self.last_refill = time.monotonic()

    async def acquire(self, amount: int) -> None:
        if self.rate <= 0 or amount <= 0:
            return
        while True:
            now = time.monotonic()
            self.tokens += (now - self.last_refill) * self.rate
            self.last_refill = now
            if self.tokens >= amount:
                self.tokens -= amount
                return
            await asyncio.sleep((amount - self.tokens) / self.rate)


class NetworkConditions:
    """Parsed CDP network conditions (latency plus per-direction throughput)."""

    def __init__(
        self,
        latency: float = 0.0,
        download_throughput: float = 0.0,
        upload_throughput: float = 0.0,
        connection_type: str = "none",
    ) -> None:
        self.latency = latency
        self.download_throughput = download_throughput
        self.upload_throughput = upload_throughput
        self.connection_type = connection_type

    @classmethod
    def from_cdp_params(cls, params: dict[str, Any]) -> "NetworkConditions":
        return cls(
            latency=max(float(params.get("latency") or 0), 0.0),
            download_throughput=float(params.get("downloadThroughput") or 0),
            upload_throughput=float(params.get("uploadThroughput") or 0),
            connection_type=str(params.get("connectionType") or "none"),
        )

    def is_active(self) -> bool:
        return (
            self.latency > 0
            or self.download_throughput > 0
            or self.upload_throughput > 0
        )


class ThrottlePolicy:
    """Shared upload/download token buckets plus latency for one conditions set."""

    def __init__(self, conditions: NetworkConditions) -> None:
        self.latency_ms = conditions.latency
        self.upload = TokenBucket(conditions.upload_throughput)
        self.download = TokenBucket(conditions.download_throughput)

    async def wait_for_request(self, byte_count: int) -> None:
        if self.latency_ms > 0:
            await asyncio.sleep(self.latency_ms / 1000)
        await self.upload.acquire(byte_count)


class PendingRedirect:
    """A 3xx response awaiting its redirected follow-up request."""

    def __init__(
        self,
        request_id: str,
        redirect_url: str,
        status: int,
        status_text: str,
        headers: dict[str, str],
        mime_type: str,
        body_len: int,
        timing: dict[str, float],
        response_params: dict[str, Any],
        expires_at: float,
    ) -> None:
        self.request_id = request_id
        self.redirect_url = redirect_url
        self.status = status
        self.status_text = status_text
        self.headers = headers
        self.mime_type = mime_type
        self.body_len = body_len
        self.timing = timing
        self.response_params = response_params
        self.expires_at = expires_at


class CDPBridge:
    def __init__(self) -> None:
        self.target_id = str(uuid.uuid4())
        self.clients: set[web.WebSocketResponse] = set()
        self.response_bodies: dict[str, bytes] = {}
        self.request_seq = 0
        self.runner: web.AppRunner | None = None
        self.cache_disabled = False
        self.offline = False
        self.default_conditions: NetworkConditions | None = None
        self.url_rules: list[tuple[URLPattern | None, NetworkConditions]] = []
        self._policies: dict[tuple[float, float, float], ThrottlePolicy] = {}
        self._conns_seen: set[int] = set()
        self._pending_redirects: dict[str, PendingRedirect] = {}
        self.network_rule_seq = 0

        self.app = web.Application()
        self.app.router.add_get("/json/version", self.json_version)
        self.app.router.add_get("/json", self.json_list)
        self.app.router.add_get("/json/list", self.json_list)
        self.app.router.add_get(f"/{self.target_id}", self.websocket)

    def running(self) -> None:
        asyncio.get_running_loop().create_task(self.start_server())

    def done(self) -> None:
        if self.runner:
            asyncio.get_running_loop().create_task(self.runner.cleanup())

    async def start_server(self) -> None:
        self.runner = web.AppRunner(self.app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, CDP_HOST, CDP_PORT)
        await site.start()
        ctx.log.info(f"CDP discovery endpoint: http://{CDP_HOST}:{CDP_PORT}/json/list")

    async def json_version(self, request: web.Request) -> web.Response:
        return web.json_response({
            "Browser": "",
            "Protocol-Version": "1.1",
        })

    async def json_list(self, request: web.Request) -> web.Response:
        ws_url = f"{CDP_HOST}:{CDP_PORT}/{self.target_id}"
        return web.json_response([{
            "description": "mitmproxy addon that exposes captured HTTP flows as a Chrome DevTools target.",
            "devtoolsFrontendUrl": f"devtools://devtools/bundled/js_app.html?experiments=true&v8only=true&ws={ws_url}",
            "devtoolsFrontendUrlCompat": f"devtools://devtools/bundled/inspector.html?experiments=true&v8only=true&ws={ws_url}",
            "id": self.target_id,
            "title": "mitmproxy-network-inspection-addon",
            "type": "node",
            "url": "file://",
            "webSocketDebuggerUrl": f"ws://{ws_url}",
        }])

    async def websocket(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.clients.add(ws)
        ctx.log.info(f"DevTools frontend attached ({len(self.clients)} total)")

        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    await self.handle_cdp_command(ws, json.loads(msg.data))
                elif msg.type == WSMsgType.ERROR:
                    ctx.log.warn(f"CDP WebSocket error: {ws.exception()}")
        finally:
            self.clients.discard(ws)
            ctx.log.info(f"DevTools frontend detached ({len(self.clients)} remaining)")

        return ws

    async def handle_cdp_command(self, ws: web.WebSocketResponse, msg: dict[str, Any]) -> None:
        msg_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}

        if method == "Network.setCacheDisabled":
            self.cache_disabled = bool(params.get("cacheDisabled", False))
            await self.send_result(ws, msg_id)
            return

        if method == "Network.emulateNetworkConditions":
            self.set_global_conditions(params)
            await self.send_result(ws, msg_id)
            return

        if method == "Network.emulateNetworkConditionsByRule":
            rule_ids = self.handle_network_conditions_by_rule(params)
            await self.send_result(ws, msg_id, {"ruleIds": rule_ids})
            return

        if method == "Network.getResponseBody":
            request_id = params.get("requestId", "")
            body = self.response_bodies.get(request_id, b"")
            await ws.send_json({
                "id": msg_id,
                "result": {
                    "body": base64.b64encode(body).decode("ascii"),
                    "base64Encoded": True,
                },
            })
            return

        if method == "Page.getResourceTree":
            await ws.send_json({
                "id": msg_id,
                "result": {
                    "frameTree": {
                        "frame": {
                            "id": "mitmproxy-frame",
                            "loaderId": "mitmproxy-loader",
                            "url": "about:blank",
                            "securityOrigin": "about:blank",
                            "mimeType": "text/plain",
                        },
                        "resources": [],
                    }
                },
            })
            return

        if msg_id is not None:
            await self.send_result(ws, msg_id)

    async def send_result(
        self,
        ws: web.WebSocketResponse,
        msg_id: Any,
        result: dict[str, Any] | None = None,
    ) -> None:
        if msg_id is not None:
            await ws.send_json({"id": msg_id, "result": result or {}})

    def set_global_conditions(self, params: dict[str, Any]) -> None:
        conditions = NetworkConditions.from_cdp_params(params)
        self.default_conditions = conditions if conditions.is_active() else None
        self.offline = bool(params.get("offline", False))
        self._policies.clear()

    def handle_network_conditions_by_rule(self, params: dict[str, Any]) -> list[str]:
        rules = []
        rule_ids = []

        for condition in params.get("matchedNetworkConditions") or []:
            self.network_rule_seq += 1
            rule_ids.append(f"network-rule-{self.network_rule_seq}")
            pattern = self.compile_url_pattern(condition.get("urlPattern"))
            condition_params = condition.get("networkCondition") or condition
            rules.append((pattern, NetworkConditions.from_cdp_params(condition_params)))

        self.url_rules = rules
        self.offline = bool(params.get("offline", False))
        self._policies.clear()
        return rule_ids

    @staticmethod
    def compile_url_pattern(url_pattern: Any) -> URLPattern | None:
        if url_pattern in (None, "", "*"):
            return None
        return URLPattern(str(url_pattern))

    def resolve_policy(self, url: str) -> ThrottlePolicy | None:
        conditions = self.conditions_for_url(url)
        if conditions is None or not conditions.is_active():
            return None
        key = (
            conditions.latency,
            conditions.download_throughput,
            conditions.upload_throughput,
        )
        policy = self._policies.get(key)
        if policy is None:
            policy = ThrottlePolicy(conditions)
            self._policies[key] = policy
        return policy

    def conditions_for_url(self, url: str) -> NetworkConditions | None:
        for pattern, conditions in self.url_rules:
            if pattern is None or pattern.test(url):
                return conditions
        return self.default_conditions

    def emit(self, method: str, params: dict[str, Any]) -> None:
        if not self.clients:
            return
        event = {"method": method, "params": params}
        for ws in list(self.clients):
            asyncio.get_running_loop().create_task(ws.send_json(event))

    def next_request_id(self) -> str:
        self.request_seq += 1
        return f"req-{self.request_seq}"

    async def request(self, flow: http.HTTPFlow) -> None:
        self.prune_expired_redirects()

        if self.cache_disabled:
            self.disable_request_cache(flow)

        body = flow.request.raw_content or b""
        redirect = self._pending_redirects.pop(self.strip_fragment(flow.request.pretty_url), None)
        if redirect is not None:
            request_id = redirect.request_id
            request_time = time.monotonic()
            flow.metadata["cdp_request_id"] = request_id
            flow.metadata["cdp_request_time"] = request_time
            self.emit("Network.requestWillBeSent", {
                "requestId": request_id,
                "loaderId": "mitmproxy-loader",
                "documentURL": flow.request.pretty_url,
                "request": {
                    "url": flow.request.pretty_url,
                    "method": flow.request.method,
                    "headers": dict(flow.request.headers),
                    "postData": flow.request.get_text(strict=False) if body and len(body) < 50_000 else None,
                    "hasPostData": bool(body),
                },
                "timestamp": request_time,
                "wallTime": time.time(),
                "initiator": {"type": "redirect"},
                "type": self.resource_type(flow.request.headers, None),
                "frameId": "mitmproxy-frame",
                "redirectResponse": {
                    "url": redirect.redirect_url,
                    "status": redirect.status,
                    "statusText": redirect.status_text,
                    "headers": redirect.headers,
                    "mimeType": redirect.mime_type,
                    "connectionReused": False,
                    "connectionId": 0,
                    "encodedDataLength": redirect.body_len,
                    "fromDiskCache": False,
                    "fromServiceWorker": False,
                    "securityState": "secure" if flow.request.scheme == "https" else "neutral",
                    "timing": redirect.timing,
                },
                "redirectHasExtraInfo": True,
            })
            self.emit("Network.requestWillBeSentExtraInfo", {
                "requestId": request_id,
                "associatedCookies": [],
                "headers": dict(flow.request.headers),
                "redirectHeaders": redirect.headers,
                "connectTiming": {
                    "requestTime": request_time,
                },
            })
        else:
            request_id = self.next_request_id()
            flow.metadata["cdp_request_id"] = request_id
            request_time = time.monotonic()
            flow.metadata["cdp_request_time"] = request_time
            self.emit("Network.requestWillBeSent", {
                "requestId": request_id,
                "loaderId": "mitmproxy-loader",
                "documentURL": flow.request.pretty_url,
                "request": {
                    "url": flow.request.pretty_url,
                    "method": flow.request.method,
                    "headers": dict(flow.request.headers),
                    "postData": flow.request.get_text(strict=False) if body and len(body) < 50_000 else None,
                    "hasPostData": bool(body),
                },
                "timestamp": time.monotonic(),
                "wallTime": time.time(),
                "initiator": {"type": "other"},
                "type": self.resource_type(flow.request.headers, None),
                "frameId": "mitmproxy-frame",
            })
            self.emit("Network.requestWillBeSentExtraInfo", {
                "requestId": request_id,
                "associatedCookies": [],
                "headers": dict(flow.request.headers),
                "connectTiming": {
                    "requestTime": request_time,
                },
            })

        if self.offline:
            flow.metadata["cdp_offline_failed"] = True
            flow.response = http.Response.make(
                503,
                b"Network offline by DevTools emulation.",
                {
                    "content-type": "text/plain; charset=utf-8",
                    "cache-control": "no-store",
                },
            )
            self.emit_loading_failed(flow, OFFLINE_ERROR_TEXT)
            return

        policy = self.resolve_policy(flow.request.pretty_url)
        if policy is not None:
            await policy.wait_for_request(len(body))
        flow.metadata["cdp_send_end"] = time.monotonic()

    async def response(self, flow: http.HTTPFlow) -> None:
        if flow.metadata.get("cdp_offline_failed"):
            return

        request_id = flow.metadata.get("cdp_request_id")
        if not request_id or not flow.response:
            return

        body = flow.response.raw_content or b""
        policy = self.resolve_policy(flow.request.pretty_url)
        request_time = flow.metadata.get("cdp_request_time") or time.monotonic()
        send_end = flow.metadata.get("cdp_send_end") or time.monotonic()
        receive_headers_start = time.monotonic()
        conn_reused, connect_start, connect_end, ssl_start, ssl_end = (
            self.connection_timing(flow.server_conn, request_time)
        )

        decoded_body = flow.response.content or body
        if len(decoded_body) < BODY_LIMIT:
            self.response_bodies[request_id] = decoded_body

        content_type = flow.response.headers.get("content-type", "")
        timing = {
            "requestTime": request_time,
            "proxyStart": 0,
            "proxyEnd": 0,
            "dnsStart": connect_start,
            "dnsEnd": connect_start,
            "connectStart": connect_start,
            "connectEnd": connect_end,
            "sslStart": ssl_start,
            "sslEnd": ssl_end,
            "workerStart": -1,
            "workerReady": -1,
            "sendStart": send_end,
            "sendEnd": send_end,
            "pushStart": 0,
            "pushEnd": 0,
            "receiveHeadersStart": receive_headers_start,
            "receiveHeadersEnd": receive_headers_start,
        }
        self.emit("Network.responseReceivedExtraInfo", {
            "requestId": request_id,
            "blockedCookies": [],
            "headers": dict(flow.response.headers),
            "resourceIPAddressSpace": "Unknown",
            "statusCode": flow.response.status_code,
        })

        if self.register_redirect(
            flow,
            request_id,
            content_type,
            timing,
            receive_headers_start,
            len(body),
        ):
            return

        self.emit("Network.responseReceived", {
            "requestId": request_id,
            "loaderId": "mitmproxy-loader",
            "timestamp": receive_headers_start,
            "type": self.resource_type(flow.request.headers, content_type),
            "hasExtraInfo": True,
            "response": {
                "url": flow.request.pretty_url,
                "status": flow.response.status_code,
                "statusText": flow.response.reason,
                "headers": dict(flow.response.headers),
                "mimeType": content_type.split(";")[0] or "application/octet-stream",
                "connectionReused": conn_reused,
                "connectionId": 0,
                "remoteIPAddress": flow.server_conn.ip_address[0] if flow.server_conn.ip_address else "",
                "remotePort": flow.server_conn.ip_address[1] if flow.server_conn.ip_address else 0,
                "fromDiskCache": False,
                "fromServiceWorker": False,
                "encodedDataLength": len(body),
                "protocol": flow.request.http_version,
                "securityState": "secure" if flow.request.scheme == "https" else "neutral",
                "timing": timing,
            },
            "frameId": "mitmproxy-frame",
        })

        await self.emit_data_received(request_id, len(body), policy)

        self.emit("Network.loadingFinished", {
            "requestId": request_id,
            "timestamp": time.monotonic(),
            "encodedDataLength": len(body),
        })

    def register_redirect(
        self,
        flow: http.HTTPFlow,
        request_id: str,
        content_type: str,
        timing: dict[str, float],
        response_timestamp: float,
        body_len: int,
    ) -> bool:
        status = flow.response.status_code
        if status not in REDIRECT_STATUSES:
            return False
        location = flow.response.headers.get("location")
        if not location:
            return False
        mime_type = content_type.split(";")[0] or "application/octet-stream"
        resolved = urljoin(flow.request.pretty_url, location.strip())
        self._pending_redirects[self.strip_fragment(resolved)] = PendingRedirect(
            request_id=request_id,
            redirect_url=flow.request.pretty_url,
            status=status,
            status_text=flow.response.reason,
            headers=dict(flow.response.headers),
            mime_type=mime_type,
            body_len=body_len,
            timing=timing,
            response_params={
                "requestId": request_id,
                "loaderId": "mitmproxy-loader",
                "timestamp": response_timestamp,
                "type": self.resource_type(flow.request.headers, content_type),
                "hasExtraInfo": True,
                "response": {
                    "url": flow.request.pretty_url,
                    "status": status,
                    "statusText": flow.response.reason,
                    "headers": dict(flow.response.headers),
                    "mimeType": mime_type,
                    "connectionReused": False,
                    "connectionId": 0,
                    "remoteIPAddress": flow.server_conn.ip_address[0] if flow.server_conn.ip_address else "",
                    "remotePort": flow.server_conn.ip_address[1] if flow.server_conn.ip_address else 0,
                    "fromDiskCache": False,
                    "fromServiceWorker": False,
                    "encodedDataLength": body_len,
                    "protocol": flow.request.http_version,
                    "securityState": "secure" if flow.request.scheme == "https" else "neutral",
                    "timing": timing,
                },
                "frameId": "mitmproxy-frame",
            },
            expires_at=time.monotonic() + REDIRECT_WINDOW_SECONDS,
        )
        return True

    def prune_expired_redirects(self) -> None:
        if not self._pending_redirects:
            return
        now = time.monotonic()
        for key, pending in list(self._pending_redirects.items()):
            if pending.expires_at > now:
                continue
            del self._pending_redirects[key]
            self.emit("Network.responseReceived", pending.response_params)
            self.emit("Network.loadingFinished", {
                "requestId": pending.request_id,
                "timestamp": pending.response_params["timestamp"],
                "encodedDataLength": pending.body_len,
            })

    @staticmethod
    def strip_fragment(url: str) -> str:
        return url.split("#", 1)[0]

    def connection_timing(
        self,
        server_conn: Any,
        request_time: float,
    ) -> tuple[bool, float, float, float, float]:
        """Return (reused, connect_start, connect_end, ssl_start, ssl_end) in monotonic seconds.

        Only the first flow that establishes an upstream connection reports its
        connect/SSL phases; subsequent flows reusing the connection report 0 and
        ``reused=True``. DNS resolution is not recorded by mitmproxy, so the DNS
        segment is rendered as a zero-width span at the connect start.
        """
        connect_start = connect_end = ssl_start = ssl_end = 0.0
        if server_conn is None:
            return True, connect_start, connect_end, ssl_start, ssl_end

        conn_id = id(server_conn)
        if conn_id in self._conns_seen:
            return True, connect_start, connect_end, ssl_start, ssl_end
        self._conns_seen.add(conn_id)

        wall_offset = time.time() - time.monotonic()

        def to_monotonic(wall_ts: float | None) -> float:
            if not wall_ts:
                return 0.0
            return max(wall_ts - wall_offset, request_time)

        connect_start = to_monotonic(server_conn.timestamp_start)
        connect_end = to_monotonic(server_conn.timestamp_tcp_setup)
        if server_conn.timestamp_tls_setup:
            ssl_start = connect_end if connect_end else connect_start
            ssl_end = to_monotonic(server_conn.timestamp_tls_setup)
        return False, connect_start, connect_end, ssl_start, ssl_end

    async def emit_data_received(self, request_id: str, byte_count: int, policy: ThrottlePolicy | None) -> None:
        remaining = byte_count
        while remaining > 0:
            chunk = min(DATA_CHUNK_SIZE, remaining)
            if policy is not None:
                await policy.download.acquire(chunk)
            remaining -= chunk
            self.emit("Network.dataReceived", {
                "requestId": request_id,
                "timestamp": time.monotonic(),
                "dataLength": chunk,
                "encodedDataLength": chunk,
            })

    def error(self, flow: http.HTTPFlow) -> None:
        request_id = flow.metadata.get("cdp_request_id")
        if not request_id:
            return
        self.emit("Network.loadingFailed", {
            "requestId": request_id,
            "timestamp": time.monotonic(),
            "type": "Fetch",
            "errorText": str(flow.error) if flow.error else "net::ERR_FAILED",
        })

    @staticmethod
    def disable_request_cache(flow: http.HTTPFlow) -> None:
        for header in CACHE_BYPASS_HEADERS:
            try:
                del flow.request.headers[header]
            except KeyError:
                pass

        flow.request.headers["cache-control"] = "no-cache"
        flow.request.headers["pragma"] = "no-cache"

    def emit_loading_failed(self, flow: http.HTTPFlow, error_text: str) -> None:
        request_id = flow.metadata.get("cdp_request_id")
        if not request_id:
            return

        self.emit("Network.loadingFailed", {
            "requestId": request_id,
            "timestamp": time.monotonic(),
            "type": self.resource_type(flow.request.headers, None),
            "errorText": error_text,
        })

    @staticmethod
    def resource_type(headers: http.Headers, content_type: str | None) -> str:
        accept = headers.get("accept", "").lower()
        ct = (content_type or "").lower()
        if "json" in ct or "json" in accept:
            return "XHR"
        if "javascript" in ct:
            return "Script"
        if "css" in ct:
            return "Stylesheet"
        if "html" in ct:
            return "Document"
        if ct.startswith("image/"):
            return "Image"
        return "Fetch"


addons = [CDPBridge()]
