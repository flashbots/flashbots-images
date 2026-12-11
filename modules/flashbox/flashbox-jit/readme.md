# flashbox-jit: the JIT router box

A flashbox image that runs [jit-router](https://github.com/flashbots/jit-router) for outside builders, so the TDX attestation covers the router itself. The design is router#337 (multi-builder JIT router RFC).

It reuses the flashbox base (`modules/flashbox/common` and `observability`): attestation, the encrypted `/persistent` disk, the host firewall, the operator's restricted shell, and Prometheus remote_write. Unlike flashbox-l1 there is no searcher: everything that touches order flow runs on the measured host.

## What runs

| Service | What | Pinned by |
|---|---|---|
| `jit-router` | answers `Route` / `WatchRoute` on `:50051` | release `v0.15.0-rc.15`, sha256 in `mkosi.build` |
| `reth` | chain state for jit-router (`127.0.0.1:8545`, with `trace`) | `v2.12.1` tarball sha256 in `mkosi.build` |
| `lighthouse` | consensus client | same build as flashbox-l1 |
| `jit-router-setup` | fetches secrets from Vault at boot into `/run/jit-router-secrets` | |
| `attested-tls-proxy` | TDX quote on `:8745` | flashbox common |
| `prometheus` | sends `flashbox:*` series only | flashbox observability |

The searcher container, `input-only-proxy` and `delay-pipe` are masked.

## Flows

| Direction | Peer | Port | Mode |
|---|---|---|---|
| in | allowlisted builders (`BUILDER_ALLOWLIST`) | 50051 | production |
| in | anyone | 22 (operator commands), 8745 (attestation) | always |
| in | anyone | 8080 (SSH key registration) | maintenance |
| in/out | Ethereum p2p | 9000, 30303 | always |
| out | regional BuilderNet pamm-stream (haproxy) | 8645 | always |
| out | ClickHouse Cloud (decision rows) | 8443 | always |
| out | Bebop RFQ | 443 | always |
| out | Prometheus proxy `10.88.0.100` | 443 | always |
| out | DNS, HTTP(S) (checkpoint sync) | 53, 853, 80, 443 | maintenance |

Production mode has no DNS, so ClickHouse and Bebop are reached by IP, with their hostnames in `/etc/hosts`. Both sit behind cloud load balancers; runtime resolution (flashbots-images#216) should replace the pins.

## Configuration

- `/etc/jit-router/jit-router.env`: jit-router's settings, baked into the image. A change is a new image and new measurements.
- `/etc/jit-router/universe-v6-staging-executor.json`: the pool universe.
- `/etc/jit-router/clickhouse.env`: ClickHouse endpoint, added only when the password comes from Vault.
- Secrets, from Vault `<vault_kv_path>/jit-router/<suffix>`:
  - `JIT_CH_PASSWORD`;
  - `BEBOP_API_KEY` (optional).

  Without them jit-router still routes, without decision rows or Bebop.

## Operator commands

`status`, `toggle`, `reboot [force]`, `restart-lighthouse`, `restart-jit-router`, `initialize` (disk passphrase). There is no shell.

## Building

The jit-router repo is private. The build needs a read-only token for its release assets:

```
JIT_ROUTER_GITHUB_TOKEN=... make build IMAGE=flashbox-jit
```

In CI the token is the `JIT_ROUTER_GITHUB_TOKEN` secret (`.github/workflows/flashbox-jit.yaml`). Builds through the Lima wrapper don't forward the environment: build on a Linux host with `.bypass-lima`.

To bump jit-router, change `JIT_ROUTER_TAG` and `JIT_ROUTER_SHA256` in `mkosi.build` (the sha256 of the `jit-router` asset, listed in the release's `SHA256SUMS`).
