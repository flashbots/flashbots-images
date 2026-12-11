# flashbox-jit

A flashbox for jit-router: one shared box per region that builders call for JIT routes.

It is flashbox-l1 with its own firewall and toggle config:

- lighthouse runs on the host (from `flashbox-l1`);
- jit-router and reth run in the searcher container, installed over SSH in maintenance mode;
- the files in `mkosi.extra/etc/bob` replace flashbox-l1's (this module is included after it in `images/flashbox-jit.conf`).

Nothing in `flashbox/common` or `flashbox-l1` changes.

## Network

| Chain | Rule |
|---|---|
| ALWAYS_IN | SSH control `22`, attested-tls-proxy `8745`, CL p2p `9000` |
| ALWAYS_OUT | CL p2p, NTP, Prometheus proxy, BuilderNet pamm-stream `8645` (`PAMM_FEED_IPS`) |
| MAINTENANCE_IN | SSH data plane `10022`, SSH register `8080`, EL p2p `30303` |
| MAINTENANCE_OUT | DNS, `80`, `443`, EL p2p |
| PRODUCTION_IN | jit-router gRPC `50051` from `BUILDER_ALLOWLIST` |
| PRODUCTION_OUT | none |

Compared with flashbox-l1, it adds the router's gRPC port and the pamm-stream feed. It drops the searcher input channels, the Flashbots bundle and tx-stream endpoints, and the BuilderNet bundle endpoints.

## Decision rows

The router writes one JSON line per `Route` call to `/var/log/searcher/bob.log`. `delay-pipe` releases each line after 300 s, and jit-probe-sink reads them off the box with `searchersh tail-the-logs`. No ClickHouse credential is on the box.

## Open

- **Builder allowlist and pamm-stream IPs** per region. The current values are staging's.
- **Inbound flows after leaving production.** Builder connections to `50051` are not killed when the box leaves production. `toggle` kills flows by destination IP, and for inbound flows the destination is the box.
- **Source IP.** The router names builders by peer IP, so the published port must keep the client address.
- **Router health.** Whether the observability module should scrape the router's metrics into 10-minute yes/no series.
