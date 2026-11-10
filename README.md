# mitmproxy Network Inspection Addon

This addon exposes mitmproxy-captured HTTP and HTTPS flows as a Chrome DevTools Protocol target so Chrome's built-in Network panel can display proxy traffic.

## Setup

```bash
$ git clone https://github.com/7anshuai/mitmproxy-network-inspection-addon.git
$ python3 -m venv .venv
$ source .venv/bin/activate
$ pip install -r requirements.txt
```

## Run

```bash
mitmdump -s network_inspection_addon.py
```

The addon starts a CDP discovery server at:

```text
http://127.0.0.1:9229/json/list
```

Add this target in Chrome:

```text
chrome://inspect/#devices
Configure...
127.0.0.1:9229
```

Configure your browser, phone, or app to use mitmproxy as its HTTP proxy. For HTTPS traffic, install mitmproxy's CA certificate on the client device.

## Features

### Implemented

- [x] CDP discovery endpoint (`/json/version`, `/json/list`) plus a WebSocket target that attaches in `chrome://inspect`.
- [x] `Network.setCacheDisabled` — strip cache-bypass headers from proxied requests.
- [x] `Network.emulateNetworkConditions` — latency, upload/download throughput, offline emulation. Shared token buckets per conditions set (concurrent flows share aggregate bandwidth); latency applied once per request, matching Chrome.
- [x] `Network.emulateNetworkConditionsByRule` — URL-pattern rules, first match wins, identical conditions share one bucket.
- [x] `Network.getResponseBody` — cached response bodies up to 5 MB (base64).
- [x] Events — `Network.requestWillBeSent`, `Network.requestWillBeSentExtraInfo`, `Network.responseReceived`, `Network.responseReceivedExtraInfo`, `Network.loadingFinished`, `Network.loadingFailed`, plus resource-type and HTTPS security-state classification.
- [x] Waterfall fidelity — `Network.dataReceived` chunk events and `response.timing`; the Content Download segment and Request Timing panel render the throttled delivery schedule, and connect/SSL phases are reported for newly established upstream connections (DNS is not observable through mitmproxy).
- [x] Redirect chains (301/302/303/307/308) — 3xx hops rendered as `requestWillBeSent` with `redirectResponse`/`redirectHeaders`, chained via resolved `Location` within a 30s window.
- [x] Minimal `Page.getResourceTree` stub so the target attaches in DevTools.

### Planned

- [ ] `Network.setBlockedURLs` — block requests by URL pattern. *(Phase 2)*
- [ ] Request interception — `Network.setRequestInterception` with `continueInterceptedRequest`/`fulfillInterceptedRequest`/`failRequest` (modify headers/bodies, mock responses). *(Phase 2)*
- [ ] `Network.setExtraHTTPHeaders` and user-agent overrides. *(Phase 2)*
- [ ] Protocol details — `Network.canEmulateNetworkConditions`, `Network.enable`/`disable`, `Network.getRequestPostData`, `Network.searchInResponseBody`, `Network.getCertificate`. *(Phase 3)*
- [ ] WebSocket frame events — `Network.webSocketCreated`/`webSocketOpened`/`webSocketFrameSent`/`webSocketFrameReceived`/`webSocketClosed`. *(Phase 3)*
- [ ] Cookie and cache metadata — real `associatedCookies`, `Network.requestServedFromCache`, cookie inspection. *(Phase 3)*

Only the Network domain is implemented; other domains are stubs.

## Notes

- This creates a separate DevTools target for mitmproxy traffic. It does not inject requests into an existing page's Network panel.
- Response bodies are cached up to 5 MB and returned through `Network.getResponseBody`.
- mitmproxy usually exposes decoded response content through `flow.response.content`, so compressed HTML should display correctly in DevTools.
- DevTools Network controls for disabling cache and applying network presets are mapped onto proxied flows. Throttling uses shared token buckets, so concurrent flows share the configured aggregate bandwidth, and latency is applied once per request (aligned with Chrome DevTools behavior). Rules set through `Network.emulateNetworkConditionsByRule` honor their `urlPattern`.
