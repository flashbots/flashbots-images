# flashbox-jit

A box that runs Flashbots' JIT router inside an Intel TDX virtual machine. Builders send it orders and get routes back. Before a builder sends anything, its tunnel client can check which image the box runs.

Two kinds of reader need this page: the **operator**, who runs a box, and a **builder** who decides whether to send it orders.

> **Not tested on a real box yet.** The unit tests in `tests/unit` cover the scripts, the build checks and the firewall rules, in containers. The boot tests in `tests/integration/test_flashbox_jit.py` are written but have not run: everything below about booting, attestation, mode changes and builder connections comes from the code.

## How it works

- The router and lighthouse run on the host. The operator has no shell there.
- reth runs in the container, which the operator controls over SSH.
- The router's binary is private. The image holds only its SHA-256, and the box starts no other binary.
- Builders connect to port `50051` through attested TLS, from listed addresses and with listed keys.

The box is always in one of three modes. `toggle` moves to the next one:

| Mode | Builders can connect | The operator can enter the container | Next |
|---|---|---|---|
| `maintenance` (after every boot) | no | yes | `production` |
| `production` | yes | no | `stopped` |
| `stopped` | no | no | `maintenance`, after 5 minutes |

### Network

| When | In | Out |
|---|---|---|
| Always | SSH to the host `22`, attestation `8745`, lighthouse p2p `9000` | lighthouse p2p `9000`, time sync `123` and `4460`, BuilderNet price stream `8645`, metrics proxy `443` |
| Maintenance | container SSH `10022`, key registration `8080`, reth p2p `30303` | DNS `53` and `853`, `80`, `443`, reth p2p `30303` |
| Production | router `50051`, from the builders' addresses | nothing more |

The outgoing "always" rules are for the host only: what the container sends gets the rules of the mode, whatever ports it uses. So in production and when stopped, nothing that the container sends leaves the box. New connections to `8745` are limited, per address and in total. One image serves all locations, so every box accepts the builders of all of them.

## What the measurements cover

**Measured.** A change to any of these gives other measurements:

- the operating system, the kernel, the firewall and every script of the image;
- the SHA-256 of the router;
- the router's settings, for every location;
- the builders' addresses and the hashes of their keys.

**Not measured.** The operator can change these without a new image:

- **The location**: which of the image's settings files the box uses.
- **The paused list**: names that the operator tells the router to pause.
- **The operator's SSH key**, which is set once, at the first boot.
- **Everything in the container**: reth, its data and `start.sh`.

The box passes the location, the paused list and the SHA-256 of the operator's key to the router. A change to the location or the paused list counts only in maintenance. An edit made in production has no effect until the box is back in maintenance, even if the router restarts.

## For builders

### What you have to trust

- **The router's code.** The hash fixes which binary runs, but the source is private: you can't see what the binary does. The image limits where it can send data.
- **The measurements you get from Flashbots.** The pin and the settings are not in this repository, so you can't rebuild the image from it alone.
- **The operator's choice of location and paused list.**
- **The operator's reth.** The router reads the chain from it, so wrong data gives wrong routes. reth also sees what the router asks it.
- **The price stream.** It comes from outside the box and the attestation doesn't cover it. A false price gives a bad route.
- **The kernel.** The router and the operator's container share one. A kernel exploit from the container would expose orders.
- **Intel TDX and Google Cloud.** With forged Intel signatures, or physical access to the host, another machine could pass as the box.

The attestation proves that you talk to **a** box that runs this image. It doesn't prove whose box it is. For that you need the check in step 6 of [Connect](#connect).

### Who can see an order

- **During production**, only the router gets your connection. Attested TLS ends inside the router, not in a proxy in front of it.
- **After 5 minutes**, the operator can read the router's log, which can contain orders and their ids. Each line is held in memory for 5 minutes and only then written to the encrypted disk.
- **At any time, treat what is written to the container's disk as readable by the operator.** That includes anything reth stores about the router's requests. The operator has the disk's passphrase, so with access to the cloud account they can copy the disk during production and open the copy.
- **After production ends**, the operator can enter the container.
  - With `toggle` they wait 5 minutes first. The box measures them with its own clock, which the machine it runs on can influence.
  - A restart from the cloud account skips the wait, because every boot starts in maintenance. The log lines still in memory are lost, so the operator can't read those.

The box also sends coarse health metrics to Flashbots, in production too: the image's measurement, whether the container runs, whether its CPU use is under 80%, how often the kernel ran out of memory, whether the disk has space left and whether there is network traffic. They hold nothing about single orders.

### Connect

1. Create a key and a certificate. The router identifies you by the key alone:

   ```bash
   openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes \
     -keyout builder.key -out builder.pem -days 3650 -subj "/CN=builder"
   openssl x509 -in builder.pem -pubkey -noout \
     | openssl pkey -pubin -outform DER | sha256sum
   ```

2. Send Flashbots that hash and the addresses you connect from. Both are part of the image, so a change to either needs a new release.
3. Get the measurements file of the release and check it. This prints `ok`, or fails:

   ```bash
   jq -rs 'if length == 1 and (.[0] | type == "array" and length > 0 and all(.[];
       .attestation_type == "gcp-tdx" and .measurements == null and (.dcap_image_hashes
         | type == "object" and (keys - ["pe_sections"]) == ["cmdline_hash",
             "gpt_disk_guid_hash", "initrd_hash", "kernel_authenticode", "uki_authenticode"]
           and all(.[]; type == "string" and test("\\A[0-9a-f]{96}\\z")))))
     then "ok" else error("do not use this file") end' measurements-gcp.json
   ```

   Every record must have the type `gcp-tdx`: another type also accepts boxes outside Google Cloud. Every record must have its `dcap_image_hashes`: the tunnel client reads a record without them as "any measurement", so it accepts any image.
4. Run the tunnel client of [attested-tls-proxy](https://github.com/flashbots/attested-tls-proxy) v2.10.0 next to your builder:

   ```bash
   attested-tls-proxy tcp-tunnel-client \
     --listen-addr 127.0.0.1:50051 \
     --measurements-file measurements-gcp.json \
     --allow-self-signed \
     --client-attestation-type none \
     --tls-private-key-path builder.key \
     --tls-certificate-path builder.pem \
     <box address>:50051
   ```

   `--allow-self-signed` is safe here because the attestation is tied to the certificate. To check the quote, the client needs HTTPS access to `api.trustedservices.intel.com`, `certificates.trustedservices.intel.com`, `storage.googleapis.com` and `pki.goog`.
5. Point your gRPC client at `127.0.0.1:50051`, without TLS.
6. **Check the box before the first order.** Call `Info` and compare the router's SHA-256, the location, the paused list and the SHA-256 of the operator's key with the values that Flashbots sent you for the box. Send nothing if one differs.

   > **Pending.** No router release has `Info` yet. Until one does, you can't check these four values through the tunnel, or whose box it is.

The client starts to listen without contacting the box. It checks the box again for each connection, and closes yours if a check fails. The reason is in its log, for example `Measurements not accepted`.

Two things to plan for:

- **Turn on HTTP/2 keepalive in your gRPC client.** When a box leaves production its packets just stop. Without keepalive an open stream looks alive.
- **Restart the tunnel client after changing the measurements file.** It reads the file once.

## For the operator

### First boot

1. Register your SSH key. The box takes one `ssh-mldsa44-ed25519` key, once (OpenSSH 10.6 or newer makes them):

   ```bash
   ssh-keygen -t mldsa44-ed25519 -f operator
   curl --data-binary @operator.pub http://<box>:8080
   ```

   Builders can see the SHA-256 of this key. Give Flashbots the value, to send to the builders. It covers the key's type, one space and the base64 text, without the comment and without a newline:

   ```bash
   awk '{printf "%s %s", $1, $2}' operator.pub | sha256sum
   ```

2. Check the box and get its SSH host keys, as in the [attestation walkthrough](../flashbox-l1/readme.md#attestation-walkthrough). Use this image's measurements. The host keys are new after each boot.
3. Set the disk's passphrase. It can't be recovered:

   ```bash
   ssh -i operator searcher@<box> initialize
   ```

4. Fetch the host keys once more: the container's key exists only now.
5. Put reth and its start script in the container (next section), then the location, then the router.

Commands on the host are `ssh -i operator searcher@<box> <command>`: `status` (the mode), `toggle`, `logs <lines>`, `tail-the-logs`, `restart-lighthouse`, `reboot`. The container is `ssh -i operator -p 10022 root@<box>`, in maintenance only.

### reth

The box runs `/persistent/start.sh` in the container at each boot, if the file exists.

- **It must be executable** (`chmod +x`). It runs in the background, so it can stay in the foreground of reth.
- **Keep everything in `/persistent`**, the reth binary too. The container is new after each boot.
- **reth must listen on `0.0.0.0` in the container.** With `127.0.0.1` the router can't reach it. The box publishes the HTTP port only on the host's own loopback address.

```bash
#!/bin/bash
exec /persistent/reth node --datadir /persistent/reth-data \
  --authrpc.jwtsecret /secrets/jwt.hex --authrpc.addr 0.0.0.0 --authrpc.port 8551 \
  --http --http.addr 0.0.0.0 --http.port 8545 --http.api eth,net \
  >>/var/log/searcher/reth.log 2>&1
```

At the first boot, start it by hand. Let reth sync in maintenance: it has no p2p in production, where it follows the chain through lighthouse.

### Location

One of `staging-us`, `us`, `eu`, `ap`:

```bash
echo us | ssh -i operator -p 10022 root@<box> \
  'mkdir -p /persistent/jit-router && cat >/persistent/jit-router/location'
```

### Upload the router

Upload the asset `jit-router-attested` of the router's release, not `jit-router`, which has no attested TLS. The file's name on the box is its SHA-256. Upload it under another name first, so that the box never sees half a file:

```bash
sha=$(sha256sum jit-router-attested | cut -d' ' -f1)
ssh -i operator -p 10022 root@<box> \
  "cd /persistent/jit-router && cat >upload.part && mv upload.part $sha" <jit-router-attested
```

No command follows: the box looks every 10 seconds. If the hash matches the image's, it stores its own copy, deletes the upload and starts the router. The limit is 256 MiB.

### Status

```bash
ssh -i operator -p 10022 root@<box> cat /run/jit-router-status/status
```

| Line | Meaning |
|---|---|
| `disk` | `ok`, `waiting` or `refused` |
| `router` | `ready`, `not-ready` (running, but it can't answer yet) or `stopped` |
| `code` | `0`, or the first problem (below) |
| `location`, `paused` | what the router uses now |
| `sha256` | the binary that this image accepts |

| Code | Problem |
|---|---|
| `10` | the router's binary is missing |
| `11` | the binary doesn't match the hash, or can't be read |
| `12` | the location is missing or unknown |
| `13` | the paused list is invalid or can't be read |
| `14` | the box is not in maintenance and has not accepted any settings since it booted |
| `15` | the binary and the settings were accepted, but the router keeps exiting |
| `1` | anything else |

With code `12` or `13` a running router keeps the settings it has.

**With code `15`**, the router logs why it stopped, but you see that log 5 minutes later: wait, then run `logs 100`. The box starts it again after 10 seconds, with the settings of that moment.

- **A name in `paused` that the router doesn't know.** The log lists the names it accepts. Correct the file.
- **reth doesn't answer.** The router waits 5 minutes for it before it exits, so the code comes and goes. Start reth.
- **The image's settings don't fit the router.** This needs a new image.

**If the container doesn't answer after `initialize`**, the disk may have been refused: something on it was changed while the box was off, such as a symlink at its top level. Then neither the container, lighthouse nor the router starts. The status can't be read in that case, as it is only visible in the container.

### Pause

One name per line, in `/persistent/jit-router/paused`. A name has up to 40 letters, digits and underscores. Delete the file to resume.

```bash
printf 'VENUE_A\nVENUE_B\n' | ssh -i operator -p 10022 root@<box> \
  'cat >/persistent/jit-router/paused'
```

The box doesn't know the valid names, only the router does. **With one unknown name the router doesn't start at all**, and the status shows code `15`. So read the status after each change.

A change restarts the router. In production there is no way to pause: go back to maintenance, which stops all routing for at least 5 minutes.

### Go to production

1. Wait at least 20 seconds after your last edit. The box looks every 10 seconds, so **a later edit doesn't apply until the next maintenance**.
2. Read the status. Go on only with `router=ready`, `code=0` and the `location` and `paused` that you want.
3. Run `toggle`.

**`toggle` doesn't check the router.** The box goes to production without one, or with one that keeps exiting. Builders then can't connect, you can't read the status, and the way back takes at least 5 minutes. Step 2 is the only check.

To go back, run `toggle`, wait 5 minutes and run it again. The first one cuts all builders' connections.

### Logs

`logs` and `tail-the-logs` show the router's log 5 minutes late, in every mode. The newest 5 minutes are only in memory, so a reboot or a crash loses them.

### Release and rollback

A new router, setting, builder key or builder address means a new image, with new measurements.

1. Send builders the new measurements before the change. A measurements file is a list, so they can accept the old and the new image at the same time.
2. `toggle` to maintenance. Upload the new router now or after step 3: the old image ignores the file.
3. Replace the image and keep the data disk.
4. After the boot, check the box against the new measurements, fetch the host keys and run `initialize` with the same passphrase. Then fetch the host keys again, for the container's new key. The location, the paused list, reth and the SSH key are still there.
5. Read the status, then `toggle`.
6. Once nothing runs the old image, ask builders to remove its measurements.

To roll back, do the same with the old image. Its router is still stored on the disk, so it needs no upload. Builders must still accept the old measurements.

`reboot` works only in maintenance. After it, do steps 4 and 5.

### If the container is dead

Nothing restarts the container but a reboot. In production you can't read the status or enter the container, so the signs are the metrics and the router's log, which comes 5 minutes late.

1. Run `status`. In production, run `toggle`: this cuts the builders.
2. Wait 5 minutes and run `toggle` again. Now the box is in maintenance, where `reboot` works.
3. Run `reboot`, then do steps 4 and 5 of [Release and rollback](#release-and-rollback).

`toggle` refuses to go to production while the container isn't running.

## Build

The pin and the settings are not in this repository, and the build stops without them. Put these files in `modules/flashbox/flashbox-jit/mkosi.extra/etc/jit-router`, which git ignores.

> **Don't publish these files, or any image built with them, while they are private.** The image contains them in readable form, a dev image too. The publish workflow refuses this image, because it uploads to a public bucket.

| File | Content |
|---|---|
| `pins` | the SHA-256 of the release asset `jit-router-attested` |
| `settings/common.env` | settings for all locations |
| `settings/staging-us.env`, `us.env`, `eu.env`, `ap.env` | settings for one location; they win over `common.env` |

`pins` has one line, with two spaces and no comment. The name in it is always `jit-router`, not the asset's:

```
abababababababababababababababababababababababababababababababab  jit-router
```

`settings/common.env`, with example values:

```
# The box relies on these: the build refuses any other value.
JIT_ATTESTED_TLS=true
JIT_ATTESTATION_SOCKET=/run/attestation-provider/attestation.sock
JIT_DECISION_LOG=/run/jit-router-log/bob.log
ETH_RPC_URL=http://127.0.0.1:8545
HTTP_ADDR=127.0.0.1:8081

# The builders' keys: the hash from "Connect", step 1.
JIT_BUILDER_KEYS=builder-1=abababababababababababababababababababababababababababababababab
```

A location's file, with example values:

```
JIT_BOX_NAME=us
PAMM_QUOTE_STREAM_URL=ws://192.0.2.1:8645/
```

Then, from the root of the repository:

```bash
./modules/flashbox/flashbox-jit/check-config.sh modules/flashbox/flashbox-jit/mkosi.extra/etc/jit-router
make build IMAGE=flashbox-jit
make measure-portable-gcp
```

The last command writes `build/measurements-gcp.json`, the file for builders.

`check-config.sh` also runs in the build. It refuses:

- a missing file, a symlink, or any other file in `settings`;
- a `pins` line in another format, a name that is there twice, or no `jit-router`;
- a settings line that is not `NAME=value`, a comment or empty, and a name that is twice in one file;
- characters that are not printable ASCII, and a backslash in a comment;
- a value with characters other than letters, digits and `. _ : / ? = & , -`. A flat JSON object of whole numbers, such as `{"VENUE_A":1}`, is allowed;
- names it doesn't know. It knows `JIT_*`, `ETH_RPC_URL`, `GRPC_ADDR`, `HTTP_ADDR` and `PAMM_QUOTE_STREAM_URL`;
- anything that looks like a credential: a name or a URL parameter with a part such as `KEY`, `TOKEN`, `SECRET`, `PASSWORD`, `PASS` or `CREDENTIALS`, or a URL with a user or password. Settings are measured and visible, so they can't hold a secret. `JIT_BUILDER_KEYS` is the only exception: it holds hashes of public keys;
- `JIT_BOX_LOCATION` and `JIT_OPERATOR_*`, which the box sets itself;
- settings for functions that must not run on the box, such as `JIT_ADMIN_*` and `JIT_CAPTURE_*`;
- another value for the fixed settings above, or a `GRPC_ADDR` other than `0.0.0.0:50051`;
- a location without `JIT_BOX_NAME`, or with one that is not 1 to 32 characters of `a-z`, `0-9` and `-`;
- a location without `JIT_BUILDER_KEYS`, or with one that is not `builder-<number>=<64 lowercase hex>`, separated by commas. A builder can have several keys. At most 4 builders, 32 characters per name, and no key under two names.

All zeros as the pin or as a builder's key pass with a notice: they match no binary and no builder. The check doesn't know every rule of the router, so a value can pass and still keep the router from starting on the box. So before a build, start the pinned binary once with each location's settings. With Docker, from the root of the repository, with `jit-router-attested` in it:

```bash
settings=$PWD/modules/flashbox/flashbox-jit/mkosi.extra/etc/jit-router/settings
for location in staging-us us eu ap; do
  docker run --rm --platform linux/amd64 --network none --tmpfs /run/jit-router-log \
    -v "$PWD/jit-router-attested:/router:ro" -v "$settings:/settings:ro" \
    debian:trixie bash -c '
      install -m 755 /router /jit-router
      mapfile -t env < <(grep -h "^[A-Z]" /settings/common.env "/settings/$1.env")
      env -i "${env[@]}" JIT_BOX_LOCATION="$1" JIT_OPERATOR_KEY_SHA256="$(printf %064d 0)" \
        timeout 20 /jit-router >/log 2>&1
      grep -q "\"serving\"" /log && echo "$1: ok" || { echo "$1: failed"; tail -n 5 /log; }
    ' check "$location"
done
```

It has no network, so it only shows that the router accepts the settings and starts to serve. Errors about reth are normal.

The builders' addresses and the price stream's addresses are in `mkosi.extra/etc/bob/firewall-config`. The address in `PAMM_QUOTE_STREAM_URL` must be one of the latter.

An image built with the `devtools` profile has a root login. It has other measurements, which must never be given to a builder.

## Tests

`tests/unit/run.sh` needs only Docker. The boot tests need a fresh box; `INPUTS` in `tests/integration/test_flashbox_jit.py` lists what to set, and a test without its inputs is skipped:

```bash
cd tests/integration
pip install -r requirements.txt
pytest test_flashbox_jit.py                 # leaves the box in maintenance
pytest test_flashbox_jit.py --disruptive    # also reboots it, floods it and edits its disk
```
