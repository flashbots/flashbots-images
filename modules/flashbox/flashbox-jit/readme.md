# flashbox-jit

A flashbox for jit-router: one shared box per region that builders call for JIT routes.

It is flashbox-l1 with its own firewall and toggle config:

- lighthouse runs on the host (from `flashbox-l1`);
- jit-router and reth run in the searcher container, installed over SSH in maintenance mode;
- the files in `mkosi.extra/etc/bob` replace flashbox-l1's (this module is included after it in `images/flashbox-jit.conf`).

Nothing in `flashbox-l1` changes. `flashbox/common` gains one optional setting, `PRODUCTION_PORTS`, which is empty for flashbox-l1.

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

Leaving production kills the builders' connections to `50051` (`PRODUCTION_PORTS` in `toggle-config`). Maintenance opens 5 minutes later, so a router release interrupts routing for at least that long.

## Decision rows and metrics

The router writes two kinds of JSON line to `/var/log/searcher/bob.log`:

- one line per `Route` call;
- a snapshot of its Prometheus metrics every 15 s.

`delay-pipe` releases each line after 300 s. Off the box, jit-probe-sink reads them with `searchersh tail-the-logs`. It inserts the rows into ClickHouse and serves the metrics snapshots for Prometheus to scrape, with their original timestamps.

No credential is on the box, and nothing is added to the observability module.

## Open

- **Outside builders' IPs.** `firewall-config` holds per-region sets: BuilderNet nodes, plus staging-03. Their egress IPs are still to come. One image serves all three regions, so it accepts the union of the sets.
- **Source IP.** The router names builders by peer IP, so the published port must keep the client address.
