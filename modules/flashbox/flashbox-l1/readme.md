TEE Searcher
===

Using Intel TDX, Flashbots has built a way for searchers to trustlessly backrun transactions with full information, without exposing frontrunning risks. This product is currently live on Ethereum mainnet for searching on Flashbots Protect and BuilderNet's bottom of block.

- [TDX Mental Model](#tdx-mental-model)
- [Image Overview](#image-overview)
- [Firewall Rules](#firewall-rules)
- [Machine Specs and Cost](#machine-specs-and-cost)
- [Attestation Walkthrough](#attestation-walkthrough)
- [Order Flow APIs](#order-flow-apis)
  - [MEV-Share transaction stream](#searching-on-the-mev-share-transaction-stream)
  - [BuilderNet](#searching-on-buildernets-bottom-of-block)
- [Disk Persistence](#disk-persistence)
- [Searcher Commands and Services](#searcher-commands-and-services)
  - [Input Channels](#input-channels)
- [Developer Notes](#developer-notes)
- [Security](#security)

TDX Mental Model
------------------------

First, searchers verify that the TDX operator, in this case Flashbots, cannot access or observe code inside a TDX machine through a process called **attestation:**

- Searchers audit the TDX image that only their public SSH key can access the machine, and then build and measure (hash) the image locally.
- Then, searchers request and verify the measurement from the cloud provider (in our case Google Cloud Platform) is the same to confirm the exact image they audited is running on the TDX machine they will upload their code to.

But, in the TDX image, the searcher is also restricted to its own user group without root privileges. This allows us to implement sandboxing and log delays on the host safely, without the searcher being able to override or interfere with these restrictions. So, even though the searcher is given SSH access to the machine, the searcher is sufficiently restricted to guarantee they would not be able to expose any sensitive data submitted by the order flow provider.

**Importantly, implementing searcher sandboxing, log delays, and mode toggling inside the TDX VM also allows order flow providers and their users to verify their orders cannot be frontrun using TDX attestation.**

Image Overview
------------------------
There are four key features of the image:

1. **Network namespaces and firewall rules** that enforce a searcher cannot SSH into the container while transactions are being streamed in, and the only way information can leave is through the order flow provider's endpoints.
2. A **log delay** script that enforces a 5 minute (~25 block) delay until the searcher can view their machine logs.
3. **Mode switching** which allows a searcher to toggle between production and maintenance modes, where the SSH connection is cut and restored respectively.
4. **Inbound-only input channels** that let a searcher push data into the container during production mode, authenticated with their SSH key, without any path for data to flow back out.

Together, they provide the “no-frontrunning” guarantee to order flow providers while balancing searcher bot visibility and maintenance.

<img alt="tee-searcher" src="https://github.com/user-attachments/assets/de71d2ab-5a99-4ade-a9d9-cececd987e70" />

- The image will provide one rootless podman container running Ubuntu 24.04 that installs and runs OpenSSH with only the searcher’s SSH public key added to the `authorized_keys` file. The searcher will upload and manage their bot here, which typically contains a modified geth node.
- There are two modes — production and maintenance — with the following [firewall rules](#firewall-rules). During production mode, SSH connection to the container is cut, and transaction streaming begins. When searchers need to fix their bot, searchers can switch to maintenance mode, and the SSH connection is restored after a 5 minute delay.
- Mode switching is implemented using SSH and `execl`. A separate OpenSSH server is run on the host, and upon SSH connection, we use `execl` to replace the SSH program with another program that executes and ends immediately, without continuing to execute SSH. Searchers will use this SSH connection to:
    1. Encrypt and decrypt their persistent disk
    2. Toggle between production and maintenance modes
    2. Check which mode the machine is in
    3. Print delayed logs during production mode without triggering maintenance mode
- Searchers write logs to a file from their container which is also mounted on the host. The host runs [`delay-pipe`](https://github.com/flashbots/delay-pipe) to forward and delay logs from this file to another file on the host, which can be accessed externally by the searcher via the control-plane SSH command above. The delay is currently configured to be five minutes.
    - The host will also run logrotate to maintain storage usage, compressing .log files daily and deleting .log files older than five days.
- The searcher’s proprietary EL node communicates with a Lighthouse CL node run on the host over a shared JWT secret file mount and the engine API on port 8551.
- Searchers can push data (e.g. bot updates, configuration, state snapshots) into the container during production mode over two **inbound-only input channels**, without opening the SSH data plane:
    - **UDP 27017** is forwarded by podman straight into the container.
    - **TCP 27018** is terminated on the host by [input-only-proxy](https://github.com/flashbots/input-only-proxy). The proxy uses TLS 1.3 with post-quantum key exchange and requires a client certificate carrying the ML-DSA-44 half of the searcher's registered SSH public key, then forwards the decrypted stream to a Unix socket at `/persistent/input/input.sock` that the searcher's process inside the container listens on. Data is buffered without bound between the TLS reader and the socket writer, so the container's consumption speed cannot be observed by the sender. See [Input Channels](#input-channels) for the client workflow.
    - Both channels are strictly one-way: iptables in the container's network namespace drops any packet the container tries to send from ports 27017 or 27018, so the channels cannot be used to leak order flow.

To recap, searchers have two access points to the machine, both via SSH:
1. Data plane: accessing the rootless podman container through OpenSSH server
2. Control plane: executing small pre-defined scripts on the host through a second OpenSSH server

SSH, the attestation endpoint and the input channel accept only hybrid post-quantum key exchange, so recorded traffic cannot be decrypted later by a quantum computer. Each method combines a post-quantum algorithm with classical X25519.

SSH and the input channel also authenticate with post-quantum signatures: the searcher key and both SSH host keys are `ssh-mldsa44-ed25519` (ML-DSA-44 combined with Ed25519), and no other key type is accepted. One classical link remains. Searchers trust the host keys because `/pubkey` serves them behind a TDX quote, and Intel signs TDX quotes with ECDSA P-256. A host key is therefore only as trustworthy as that ECDSA signature until Intel offers post-quantum attestation.

| Port  | Service | Key exchange | Keys |
|-------|---------|--------------|------|
| 22    | Control-plane OpenSSH | `mlkem768x25519-sha256`, `sntrup761x25519-sha512` | `ssh-mldsa44-ed25519` |
| 10022 | Container OpenSSH 10.6 (built by the image, mounted into Ubuntu 24.04) | `mlkem768x25519-sha256`, `sntrup761x25519-sha512` | `ssh-mldsa44-ed25519` |
| 8745  | attested-tls-proxy | TLS 1.3, `X25519MLKEM768` | TDX quote (ECDSA P-256) |
| 27018 | input-only-proxy | TLS 1.3, `X25519MLKEM768` | ML-DSA-44 client, ML-DSA-65 server certificate |

Client requirements:
- SSH: OpenSSH 10.6 or newer. Older clients cannot use `ssh-mldsa44-ed25519` keys. Create the key with `ssh-keygen -t mldsa44-ed25519`.
- Input channel (27018): a TLS 1.3 client with `X25519MLKEM768` and ML-DSA certificates, for example OpenSSL 3.5 or newer, or the example client in the input-only-proxy repository. Creating the client certificate with `ssh_to_tls_cert.py` needs the Python `cryptography` package 49.0.0 or newer.
- Attestation (8745): an [attested-tls-proxy](https://github.com/flashbots/attested-tls-proxy) client v2.0.0 or newer, which offers `X25519MLKEM768`.

Moving from an image with Ed25519 keys: the new image refuses the Ed25519 key stored in an existing disk's LUKS header, so it needs a fresh disk. Before the upgrade, back up what you need from `/persistent`. After it, register a new `ssh-mldsa44-ed25519` key on port 8080, run `initialize` with a new passphrase, create a new input-channel client certificate from the new key, and fetch the new server certificate with `input-cert`.

Firewall Rules
------------------------
<img alt="tee-searcher-networking" src="https://github.com/user-attachments/assets/8dd72ece-44de-4907-9d2d-1dd32b7c1468" />

**IMPORTANT: Searchers, you will not have DNS access during production mode!**

**<u>Host Network Namespace iptables</u>**

| Port  | Rule                      | Source                          | Destination          | Protocol  | Production Mode | Maintenance Mode |
|-------|---------------------------|---------------------------------|----------------------|-----------|-----------------|------------------|
| 8080  | Input + Output            | SSH Registration                | Host                 | TCP       | DISABLED        | ENABLED          |
| 22    | Input                     | Control Plane: OpenSSH          | Host                 | TCP       | ENABLED         | ENABLED          |
| 10022 | Input                     | Data Plane: Open SSH            | Podman               | TCP       | DISABLED        | ENABLED          |
| 27017 | Input                     | Searcher UDP Input Channel      | Podman               | UDP       | ENABLED         | ENABLED          |
| 27018 | Input                     | Searcher TCP Input Channel ([input-only-proxy](https://github.com/flashbots/input-only-proxy)) | Host | TCP | ENABLED | ENABLED |
| 30303 | Input + Output            | Execution Client P2P            | Podman               | TCP + UDP | DISABLED        | ENABLED          |
| 9000  | Input + Output            | Consensus Client P2P            | Podman               | TCP + UDP | ENABLED         | ENABLED          |
| 443   | Output **IP WHITELISTED** | MEV-Share Transaction Stream    | Podman               | TCP       | ENABLED         | DISABLED         |
| 443   | Output **IP WHITELISTED** | BuilderNet State Diff Stream + Bundle RPC | BuilderNet RPC | TCP   | ENABLED         | DISABLED         |
| 443   | Output **IP WHITELISTED** | Flashbots Bundle RPC            | Flashbots Bundle RPC | TCP       | ENABLED         | ENABLED          |
| 53    | Output                    | DNS                             | DNS                  | TCP + UDP | DISABLED        | ENABLED          |
| 80    | Output                    | HTTP                            | HTTP                 | TCP       | DISABLED        | ENABLED          |
| 443   | Output                    | HTTPS                           | HTTPS                | TCP       | DISABLED        | ENABLED          |
| 8745  | Input                     | attested-tls-proxy              | Host                 | TCP       | ENABLED         | ENABLED          |
| 123   | Output                    | NTP                             | Host                 | UDP       | ENABLED         | ENABLED          |
| 4460  | Output                    | NTS key exchange                | Host                 | TCP       | ENABLED         | ENABLED          |

**<u>Searcher Network Namespace iptables</u>**

In production mode, all outgoing connections are IP whitelisted to builders except port 9000, which is necessary for the CL client p2p to stay in sync with the network, and ports 123 and 4460 (NTS), which are necessary to maintain time synchronization.

But, we don’t want the searcher container to be able to send state diff information out through the open ports on the host, so we block this at the searcher network namespace with iptables.

```
# CL P2P and NTP are host-only egress
iptables -A OUTPUT -p tcp --dport 9000 -j DROP
iptables -A OUTPUT -p udp --dport 9000 -j DROP
iptables -A OUTPUT -p udp --dport 123 -j DROP
iptables -A OUTPUT -p tcp --dport 123 -j DROP
iptables -A OUTPUT -p tcp --dport 4460 -j DROP

# Input channels are one-way: the container may not reply on them
iptables -A OUTPUT -p udp --sport 27017 -j DROP
iptables -A OUTPUT -p tcp --sport 27017 -j DROP
iptables -A OUTPUT -p tcp --sport 27018 -j DROP

# GCE metadata server, host.containers.internal and the host-side Prometheus metrics proxy
iptables -A OUTPUT -d 169.254.169.254 -j DROP
iptables -A OUTPUT -d 169.254.1.2 -j DROP
iptables -A OUTPUT -d 10.88.0.100 -j DROP
```

The `toggle` command refuses to switch into production mode unless every one of these rules is present in the container's network namespace.

**<u>ipv6</u>**

iptables only covers ipv4. For security purposes, we block ipv6 with a kernel flag!

Machine Specs and Cost
------------------------

We deploy GCP [Confidential VMs](https://cloud.google.com/confidential-computing/confidential-vm/docs/confidential-vm-overview) on the **c3-standard** machine series (Intel Sapphire Rapids) with Intel TDX support, in **`us-east4` (Northern Virginia)** to colocate with builders. Lighthouse (consensus) runs on the host, while the searcher runs their own execution client (modified Geth or Reth) and bot inside the container.

In the future, we hope to add bare metal support, which will lower this cost dramatically.

**<u>Machine</u>** (base price, VM only)

`c3-standard-22` is the minimum recommended size.

| Name           | vCPU | Mem (GB) | Price (USD/mo) |
|----------------|------|----------|----------------|
| c3-standard-8  | 8    | 32       | ~$294          |
| c3-standard-22 | 22   | 88       | ~$810          |
| c3-standard-44 | 44   | 176      | ~$1,619        |
| c3-standard-88 | 88   | 352      | ~$3,239        |

**<u>Disk</u>** (price per TB / month, billed on top of the machine)

| Type        | Price (USD/TB) | Per GB    |
|-------------|----------------|-----------|
| pd-balanced | ~$110          | ~$0.11/GB |
| pd-ssd      | ~$190          | ~$0.19/GB |

Total monthly cost is machine + disk — e.g. a `c3-standard-22` with 4 TB pd-balanced ≈ $810 + $440 = **~$1,250/mo**.

**<u>Egress</u>**

Networking/egress and the TDX premium are excluded from the estimates above for now.

Attestation Walkthrough
------------------------

Once searchers receive the IP for their TDX Machine deployed by Flashbots, they should first perform the process of attestation.

*At a high level, searchers will audit the minimal VM image prepared by Flashbots does not introduce malicious code and contains the right SSH configuration. Builders will audit the firewall rules and log delay. Then they will confirm that exact image is running on the TDX VM Flashbots deployed by “measuring” the image (by hashing its files) and comparing their local measurement to that measured by GCP.*

### 1. build the VM image

Searchers will need to build the image locally in order to produce the measurement in step 3, which will take around 30 minutes depending on hardware. Searchers will need Nix and a few other [prerequisites](https://github.com/flashbots/flashbots-images/tree/main?tab=readme-ov-file#prerequisites).

```bash
umask 0022
git clone https://github.com/flashbots/flashbots-images.git
cd flashbots-images

# build the Flashbox (TEE searcher sandbox) image
make build IMAGE=flashbox-l1
```

### 2. audit the VM image

There are two key components for searchers to verify: the privacy of their code on the machine (through understanding SSH access) and the privacy of their data on the attached disk (through understanding disk encryption).

**<u>Searcher SSH Key Storage and Authorization Process</u>**

*Overview*: On the first boot, the `tdx-init` program waits for a searcher SSH key, then stores it locally and embeds it in the LUKS header of the encrypted disk for persistence. On subsequent boots, the key is extracted from LUKS and placed in the `authorized_keys` file of both the OpenSSH server on the host (control plane) and OpenSSH server in the container (data plane).

1. **Initial Key Input**

The VM boots and runs `wait-for-key.service` which executes [`tdx-init waitForKey()`](https://github.com/flashbots/tdx-init/blob/c357e1b5d9bc386c3446e87bddb6dd53ac01ea97/keys.go#L42). This listens on HTTP port 8080 for POST requests containing the searcher's `ssh-mldsa44-ed25519` public key. The searcher submits it after Flashbots deploys the machine and shares its IP address. It then stores the key in two locations:
  - [`/home/searcher/.ssh/authorized_keys`](https://github.com/flashbots/tdx-init/blob/c357e1b5d9bc386c3446e87bddb6dd53ac01ea97/keys.go#L85) for the host's OpenSSH server
  - [`/etc/searcher_key`](https://github.com/flashbots/tdx-init/blob/c357e1b5d9bc386c3446e87bddb6dd53ac01ea97/keys.go#L103) for OpenSSH

Critically, `tdx-init` enforces that the SSH key can only be provided once, and [only one key](https://github.com/flashbots/tdx-init/blob/c357e1b5d9bc386c3446e87bddb6dd53ac01ea97/keys.go#L61) can be provided. So if a searcher can successfully SSH into the machine, they can be confident that only their SSH key can be used to access and control the machine.

2. **OpenSSH Configuration** (Host SSH Access)

Debian's `openssh-server` package (OpenSSH 10.6, from trixie-backports) is installed as a [base system package](https://github.com/flashbots/flashbots-images/blob/main/modules/flashbox/common/mkosi.conf) during the image build process.

OpenSSH looks for `authorized_keys` in the user's home directory under the .ssh subdirectory (`~/.ssh/authorized_keys`). The `authorized_keys` file and its containing ~/.ssh directory must only be writable by the user, otherwise OpenSSH will not allow a login using public key authentication.

On each startup, `tdx-init` retrieves the SSH key from the LUKS header, writes it to [`/home/searcher/.ssh/authorized_keys`](https://github.com/flashbots/tdx-init/blob/c357e1b5d9bc386c3446e87bddb6dd53ac01ea97/keys.go#L85), and ensures the directory is owned by the searcher user.

Note: The image restricts the server in [`10-flashbox.conf`](https://github.com/flashbots/flashbots-images/blob/main/modules/flashbox/common/mkosi.extra/etc/ssh/sshd_config.d/10-flashbox.conf): post-quantum key exchange only, no root login, no passwords, no forwarding, no PAM. Systemd's [drop-in configuration mechanism](https://github.com/flashbots/flashbots-images/blob/main/modules/flashbox/common/mkosi.extra/etc/systemd/system/ssh.service.d/flashbox.conf) is also used to ensure `ssh.service` runs after `wait-for-key.service` and generates the `ssh-mldsa44-ed25519` host key if it doesn't exist.

3. **OpenSSH Authorization** (Container SSH Access)

On each startup, `tdx-init` retrieves the SSH key from the LUKS header, and writes it to
[`/etc/searcher_key`](https://github.com/flashbots/tdx-init/blob/c357e1b5d9bc386c3446e87bddb6dd53ac01ea97/keys.go#L103).

Ubuntu 24.04's OpenSSH cannot use `ssh-mldsa44-ed25519` keys, so the image builds OpenSSH 10.6 from source into `/opt/flashbox-ssh` (see [`mkosi.build`](https://github.com/flashbots/flashbots-images/blob/main/modules/flashbox/common/mkosi.build)) and mounts that directory read-only into the container, together with its `sshd_config`. This sshd is built without PAM and reads only `/opt/flashbox-ssh/etc/sshd_config`, so `/etc/ssh/sshd_config` and `/etc/ssh/sshd_config.d` inside the container have no effect. During container startup, the SSH key is copied from `/etc/searcher_key` to [`/root/.ssh/authorized_keys`](https://github.com/flashbots/flashbots-images/blob/main/modules/flashbox/common/mkosi.extra/usr/bin/init-container.sh#L30) with the correct permissions.

**<u>Searcher Disk Encryption</u>**

On the first startup, after the searcher's SSH key is received and stored, the searcher must SSH into the machine and run the `initialize` command to encrypt their disk. Before this first SSH, complete the [Attestation Walkthrough](#attestation-walkthrough) and bind the host key served at `/pubkey` — the attested channel is up at boot, so this initial connection is verified rather than trust-on-first-use.

`Tdx-init` prompts the searcher for a passphrase via stdin, [formats]((https://github.com/flashbots/tdx-init/blob/c357e1b5d9bc386c3446e87bddb6dd53ac01ea97/passphrase.go#L43)) the disk with LUKS2 encryption using this passphrase, and [embeds]((https://github.com/flashbots/tdx-init/blob/c357e1b5d9bc386c3446e87bddb6dd53ac01ea97/passphrase.go#L77)) the searcher's SSH key as metadata in the LUKS header.

**This design ensures that only the searcher whose SSH key initialized the disk can decrypt it across image reboots.**

**<u>Input Channel Authentication</u>**

The searcher's SSH public key is also the credential for the TCP input channel on port 27018. [`input-only-proxy`](https://github.com/flashbots/input-only-proxy) reads the key from `/etc/searcher_key` and accepts only TLS client certificates carrying the ML-DSA-44 half of that exact key, so auditing this component is part of confirming that nobody else can push data into the container. The image builds it from source at the version pinned in [`mkosi.build`](https://github.com/flashbots/flashbots-images/blob/main/modules/flashbox/common/mkosi.build); the service definition is in [`input-only-proxy.service`](https://github.com/flashbots/flashbots-images/blob/main/modules/flashbox/common/mkosi.extra/etc/systemd/system/input-only-proxy.service). See [Input Channels](#input-channels) for how the channel is used.

### 2. audit and run the local measurement software

In order to leverage attestation, Flashbots:
1. uses MKOSI to ensure reproducible builds, such that each time anyone builds the image, the measurement will be the same, even on different hardware
2. packages the entire image inside the initramfs, such that any change to the image will result in a different measurement

```bash
cd flashbots-images

# assuming you've run make build IMAGE=flashbox-l1
make measure-portable
```

This writes the OS image hashes to `./build/portable_measurements.json`.

If you are deploying on GCP, use this command instead:

```bash
make measure-portable-gcp
```

This generates the same `./build/portable_measurements.json` and also writes a GCP-only attestation policy to `./build/measurements-gcp.json`.

Check that the contents of `portable_measurements.json` are identical to the same file in the [release assets of the flashbots-image release](https://github.com/flashbots/flashbots-images/releases) you are building.

> Note: at the time of the writing, compiling flashbox-l1 image is not reproducible if building under ARM mac with Rosetta. Please use x86_64 Linux for now.

### 3. audit and run the remote attestation software which requests a DCAP attestation

Flashbots uses a custom [attested TLS protocol](https://github.com/flashbots/attested-tls-proxy/blob/main/attested-tls/README.md) to retrieve a TDX DCAP attestation and compare it with expected measurement values built from the locally supplied OS image hashes.

For GCP deployments, if the clients measurement policy specifies `"attestation_type": "gcp-tdx"`, GCP provenance verification will be used in addition to DCAP quote and image measurement verification. The verifier checks the platform identifier (PPID) from the quote's PCK certificate against Google's confidential host registry. The `make measure-portable-gcp` command above specifies this in the policy to enable these checks.

After Flashbots deploys the machine to GCP and the searcher uploads their SSH public key via a POST request:

```bash
# download remote attestation tool
git clone https://github.com/flashbots/attested-tls-proxy.git
cp build/measurements-gcp.json attested-tls-proxy/measurements.json
cd attested-tls-proxy

# This will run the client proxy that is listening on port 8080
# and use the server reverse proxy on the deployed image as a target,
# marshalling the measurements.json for validation of the attestation.
cargo run --locked -- client \
  --client-attestation-type none \
  --listen-addr 127.0.0.1:8080 \
  --allow-self-signed \
  --measurements-file ./measurements.json \
  --log-debug \
  <VM IP>:8745

# If GCP provenance and attestation validate against the given image hashes,
# you should see the measurement values displayed as in the example output below.

# In a second terminal, while the client proxy remains running:
# Bind the attested host keys to known_hosts.
# This ensures the ssh server the searcher connects to is the one running on the
# attested machine. The attested :8745 channel and the host control-plane
# key are available at boot — before you run `initialize` — so the very first SSH
# is verified rather than trust-on-first-use. /pubkey returns whatever host keys
# are currently available; the container (data-plane) key joins once the disk is
# unlocked and the container is up, so re-run this then to bind it too.
git clone https://github.com/flashbots/ssh-pubkey-server

./ssh-pubkey-server/cmd/cli/add_to_known_hosts.sh \
http://127.0.0.1:8080 \
<MACHINE IP>
```

<details>
<summary>Example Output</summary>

    ```bash
    # Start the proxy client
    $ cargo run -- client --client-attestation-type none --listen-addr 127.0.0.1:8080 --allow-self-signed --measurements-file ./measurements.json --log-debug 35.255.95.67:8745
     Compiling attested-tls-proxy v1.1.1 (/home/pumkin/src/flashbots/attested-tls-proxy)
      Finished `dev` profile [unoptimized + debuginfo] target(s) in 1.17s
       Running `target/debug/attested-tls-proxy client --client-attestation-type none --listen-addr '127.0.0.1:8080' --allow-self-signed --measurements-file ./measurements.json --log-debug '35.255.95.67:8745'`
    2026-06-22T07:07:38.553942Z DEBUG attested_tls_proxy: [proxy-client] Connected to proxy server with measurements: Some(DCAP({MRTD: "feb7486608382c1ff0e15b4648ddc0acea6ca974eb53e3529f4c4bd5ffbaa20bf335cb75965cea65fe473aed9647c162", RTMR0: "e1d0235496f93f9475bf0b26d33da5c15831cfc94104d6bea7ab82db027c5f1e917d47dda6953eefae7dcb20ab6f75c4", RTMR1: "4ea5a990afef023f89e11fc32d99103d0adc91d5734664542eb980cdabc88224e1fd206d1d3b2eda71f713fdf8308a2b", RTMR2: "c42ba4fb83f99e4b90bc2a3aa9a2e81c5ac578e9a439c23b457ff7dd0d0eae958760616eff05d827289e47608e757547", RTMR3: "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"}))
      at src/lib.rs:674

    2026-06-22T07:07:38.554036Z DEBUG attested_tls_proxy::http_version: [client] Negotiated ALPN Some("flashbots-ratls/1+h2"), chosen protocol Http2
      at src/http_version.rs:39

    2026-06-22T07:07:44.356260Z DEBUG attested_tls_proxy: proxy-client accepted connection
      at src/lib.rs:594

    2026-06-22T07:07:44.356578Z DEBUG attested_tls_proxy: [proxy-client] Read incoming request from source client: Request { method: GET, uri: /pubkey, version: HTTP/1.1, headers: {"host": "127.0.0.1:8080", "user-agent": "curl/8.19.0", "accept": "*/*"}, body: Body(Empty) }
      at src/lib.rs:494

    2026-06-22T07:07:44.639534Z DEBUG attested_tls_proxy: [proxy-client] Read response from proxy-server: Response { status: 200, version: HTTP/2.0, headers: {"date": "Mon, 22 Jun 2026 07:07:44 GMT", "content-length": "1848", "content-type": "text/plain; charset=utf-8"}, body: Body(Streaming) }
    at src/lib.rs:498

    $ curl http://127.0.0.1:8080/pubkey | less
    % Total    % Received % Xferd  Average Speed  Time    Time    Time   Current
    Dload  Upload  Total   Spent   Left   Speed
    100   1848 100   1848   0      0   6480      0                              0
    ssh-mldsa44-ed25519 AAAAE3NzaC1tbGRzYTQ0LWVkMjU1MTkAAAVA... (1,792 more base64 characters)
    ```
  </details>

If attested-tls-proxy client is able to successfully make a connection to the proxy server, the searcher has now verified that they SSH into a genuine TDX VM, running the exact same image as the one they audited locally. In doing so, the searcher has also verified that no one else has access to the container or host, and they can safely upload your arbitrage bot inside ✨🚀

Order Flow APIs
------------------------

### Searching on the MEV-Share Transaction Stream

The MEV-Share transaction stream shares pending transactions with TEE searchers when the sender allows it. Flashbots Protect transactions with [fast mode](https://docs.flashbots.net/flashbots-protect/settings-guide#fast) enabled allow it by default.

These transactions are shared using the [`full` hint](https://docs.flashbots.net/flashbots-protect/settings-guide#hints), which shares all fields of individual pending transactions except for the signature (missing `v`, `r`, and `s` fields).

The MEV-Share Order Flow Auction uses the [`mev_sendBundle` format](https://docs.flashbots.net/flashbots-auction/advanced/rpc-endpoint#mev_sendbundle) for bundle submission.

For more information, please visit the [Flashbots Protect and MEV-Share Order Flow Auction documentation](https://docs.flashbots.net/flashbots-mev-share/introduction), which has instructions and libraries for subscribing to MEV-Share and submitting backrun bundles.

To subscribe to transactions, connect to the server:
```
https://tx.tee-searcher.flashbots.net
```

To submit bundles, connect to the server:
```
https://backruns.tee-searcher.flashbots.net
```

### Searching on BuilderNet's Bottom of Block

BuilderNet serves both the state diff stream and bundle submission over the same HTTPS endpoint (`rpc.buildernet.org`). Because they share one endpoint, both are reachable only in **production mode** — unlike the Flashbots bundle RPC, which is always on.

**<u>Subscribing to BuilderNet's State Diff Stream</u>**

**Connecting**

Connect to the server located at:
```
wss://rpc.buildernet.org/bob
```

Use the `eth_subscribe` method to subscribe to state diffs:

```json
{"method":"eth_subscribe","params":["flashbots_stateDiffs"]}
```

**Response**

```json
{
  "jsonrpc": "2.0",
  "result": "whzoOReHirSJxxF8Z0bqvbghmXjD3hWRW0",
  "id": 1
}
```

You'll start receiving state diffs:

```
{
  "jsonrpc": "2.0",
  "method": "eth_subscription",
  "params": {
    "subscription": "whzoOReHirSJxxF8Z0bqvbghmXjD3hWRW0",
    "result": {
      "blockNumber": "String",  // hex encoded block number the block builder is currently building for
      "blockTimestamp": "String",  // hex encoded seconds since the unix epoch
      "blockUuid": "String",  // a UUID V4 that is used to identify the current block being streamed
      "stateOverrides": "Object" {  // a nested object of changed addresses to changed storage slot keys and their updated value
        "address": {
          "balance": "String"
          "code": "String"  // ONLY IF CONTRACT IS DEPLOYED IN THIS BLOCK
          "nonce": "String"
          "stateDiff": {
            "<storage slot>": "String"
          }
        }
      }
    }
  }
}
```
<details>
<summary>Example Output</summary>

    ```json
    2024-12-03 23:46:27,370 - __main__ - INFO - Initializing WebSocket connection to ws://127.0.0.1:8547
    2024-12-03 23:46:27,375 - __main__ - INFO - Subscribed to state diffs
    2024-12-03 23:46:27,377 - __main__ - INFO - Subscription response: {"jsonrpc":"2.0","result":"aYF2ehyZ8I4fz3rxkkRiOxtnfFqWosI9HC","id":1}
    2024-12-03 23:46:33,108 - __main__ - INFO - Parsed state diff: {
      "jsonrpc": "2.0",
      "method": "eth_subscription",
      "params": {
        "subscription": "aYF2ehyZ8I4fz3rxkkRiOxtnfFqWosI9HC",
        "result": {
          "blockNumber": "0x1456624",
          "blockTimestamp": "0x674f985b",
          "blockUuid": "b3041804-c0ff-4628-9581-29910f78593e",
          "stateOverrides": {
            "0x0000000000a39bb272e79075ade125fd351887ac": {
              "balance": "0x35c9406dfc78d4448d9",
              "nonce": "0x1",
              "stateDiff": {
                "0xffc5f4bf805d0f20d7ba2d180bf4492e98716db6def51fb60972294b5ba556cf": "0x0000000000000000000000000000000000000000000000000905438e60010000"
              }
            },
            "0x111111111117dc0aa78b770fa6a738034120c302": {
              "stateDiff": {
                "0xc0ec8fbf02d70b2873f5a76f503e97bd1b0ca8048ab517fad231214a74ebe459": "0x0000000000000000000000000000000000000000000ebc80f5e0cbee39cca338",
                "0xcb4547a880ed764ae6e3838e74f0795915d3b91357e4852c97ce6e0cdcf6c023": "0x0000000000000000000000000000000000000000000000000000000000000000"
              }
            },
            "0x1a44076050125825900e736c501f859c50fe728c": {
              "stateDiff": {
                "0xe988aa870f58bb597aadbc090e6f5508b7e93c0ad1d3effac7f5825387d9975e": "0x05626211c42f691c213286fd1cc93859d96b1e96d1e919cd2738013a25857823"
              }
            },
            "0x9355d11cb5c6e8a301d131c5ee1c7fdc032dbb9a": {
              "balance": "0x0",
              "code": "0x363d3d373d3d3d363d735397d0869aba0d55e96d5716d383f6e1d8695ed75af43d82803e903d91602b57fd5bf3000000000000000000000000000000000000000000000000000000000000000000",
              "nonce": "0x1",
              "stateDiff": {
                "0x0000000000000000000000000000000000000000000000000000000000000000": "0x000000000000000000000101679fb19dec9d66c34450a8563ffdfd29c04e615a"
              }
            }
          }
        }
      }
    }
    ```
</details>


**<u>Sending Bottom of Block Bundles to BuilderNet RPC</u>**

Connect to the server located at:
```
https://rpc.buildernet.org
```

Use the `eth_sendBobBundle` method to submit bundles:

```
{
  "jsonrpc": "2.0",
  "id": 1,
  "method": "eth_sendBobBundle",
  "params": [
    { // regular eth_sendBundle fields
      txs,
      blockNumber,
      targetPools, // Optional Array[String], pool (contract) addresses this bundle waits on. Alias of targetAddresses
      targetSlots  // Optional Array[Array[String]], storage slots to watch, one list per entry in targetPools. An empty list watches the whole contract
    }
  ]
}
```

Note: `targetPools` and `targetSlots` go inside the bundle object. Each pool address is a state filter: BuilderNet simulates the bundle only after a block it builds changes that contract (or, when `targetSlots` is set, one of the listed slots). Without `targetPools`, the bundle is simulated once against the first block available. The number of pools and slots per pool is capped, and a bundle over the cap is rejected with an error naming the limit. The older positional form, `[bundle, targetUuid, targetPools]`, is still accepted, but its trailing `targetUuid` and `targetPools` params are ignored.

Disk Persistence
------------------------

This universal, Mkosi-based version implements additional capabilities which allow searchers to persist data across restarts and version upgrades without sacrificing data privacy and integrity.
When the image boots up, it will open an HTTP server at port 8080 and wait for the searcher's `ssh-mldsa44-ed25519` public key. The searcher POSTs the public key file to that port. The comment at the end of the line is ignored:

```
ssh-keygen -t mldsa44-ed25519
curl --data-binary @$HOME/.ssh/id_mldsa44_ed25519.pub http://<vm-ip>:8080
```

The server accepts only the first valid key and refuses other key types.

This step is done only once, when the persistent disk has not yet been initialized.

Then, using the control-plane SSH port (22), searchers initialize or decrypt an existing disk by running the "initialize" command. (This step is necessary on each boot.) On the first boot, this will prompt the searcher for a password via stdin. When searchers initialize a disk, it will store the previously supplied public key in plaintext inside of the LUKS header so it can be retrieved automatically on subsequent boots.

```
ssh -i /path/to/.ssh/id_mldsa44_ed25519 searcher@<machine IP> initialize
```

Searcher Commands and Services
---
On the first login after deployment or image upgrade, remember to initialize and decrypt the persistent disk.
```
ssh -i /path/to/.ssh/id_mldsa44_ed25519 searcher@<machine IP> initialize
```

The control plane is served on port 22, where searchers can switch modes, check status, and print logs during production mode.

```bash
# switch mode
ssh searcher@<machine ip> toggle

# what mode is it in?
ssh searcher@<machine ip> status

# print out last 100 logs from today
ssh searcher@<machine ip> logs 100

# tail the logs
ssh searcher@<machine ip> tail-the-logs

# restart lighthouse on the host
ssh searcher@<machine ip> restart-lighthouse

# print the input-only-proxy TLS server certificate (see Input Channels below)
ssh searcher@<machine ip> input-cert

# reboot the host virtual machine. Optional: --force
ssh searcher@<machine ip> reboot [--force] 
```

The data plane is served on port 10022, where searchers can SSH inside their rootless podman container to configure their bot.

```bash
# ssh inside podman container
ssh -p 10022 root@<machine IP>

# write logs to this file for log output service to pick up
/var/log/searcher/bob.log

# configure EL to use this shared mount to communicate with lighthouse on the host
/secrets/jwt.hex

# listen on this Unix socket to receive data sent over the TCP input channel (port 27018)
/persistent/input/input.sock

# disk
/persistent

# working geth config
geth --datadir /persistent \
  --authrpc.jwtsecret /secrets/jwt.hex \
  --authrpc.port 8551 \
  --authrpc.addr 0.0.0.0 \ # important!
  --http \
  --ws \
  --http.api eth,web3,net,txpool,admin \
  --ws.api eth,web3,net,txpool,admin \
  --syncmode snap \

# view lighthouse logs
tail -f /var/log/lighthouse/beacon.log
```

### **lighthouse**

Lighthouse is run on the host with the following configuration:

```bash
--network mainnet \
--execution-endpoint http://localhost:8551 \
--execution-jwt /tmp/jwt.hex \
--checkpoint-sync-url https://mainnet.checkpoint.sigp.io \
--disable-deposit-contract-sync \
--datadir "/persistent/lighthouse" \
--disable-optimistic-finalized-sync \
--disable-quic
```

### **input channels**

Two inbound-only channels let searchers stream data into the container while in production mode, when the SSH data plane is closed.

**<u>UDP 27017</u>**

Podman forwards UDP port 27017 directly into the container. The image adds no authentication or encryption on this channel; whatever the searcher runs behind it is responsible for that. Anything the container tries to send back from port 27017 is dropped.

**<u>TCP 27018 (input-only-proxy)</u>**

TCP port 27018 is served on the host by [input-only-proxy](https://github.com/flashbots/input-only-proxy), a small Rust daemon pinned in [`mkosi.build`](https://github.com/flashbots/flashbots-images/blob/main/modules/flashbox/common/mkosi.build). It runs with:

```bash
input-only-proxy \
  --listen 0.0.0.0:27018 \
  --unix-socket /persistent/input/input.sock \
  --pubkey-file /etc/searcher_key \
  --cert-base-path /persistent/input-proxy
```

How it works:

- **Encryption**: TLS 1.3 with the hybrid post-quantum `X25519MLKEM768` key exchange only. A client that offers only classical key exchange fails the handshake.
- **Authentication**: the connection is TLS 1.3 with mutual authentication. The client must present an ML-DSA-44 certificate whose public key equals the ML-DSA-44 half of the searcher's registered `ssh-mldsa44-ed25519` key in `/etc/searcher_key`, and sign the handshake with that key. Any other key gets a TLS `AccessDenied` alert. Since only one SSH key can ever be registered, only the searcher can use the channel.
- **Server certificate**: self-signed ML-DSA-65, generated on first run and stored on the encrypted persistent disk as `/persistent/input-proxy.crt` and `.key`. Fetch it with the `input-cert` control-plane command and pin it in your client. The control-plane host key you fetched via the attested `/pubkey` endpoint is what makes that fetch trustworthy. The certificate is regenerated if the disk is re-initialized.
- **Unidirectional**: bytes flow only from the client to the container. The proxy never writes back to the TCP client, and the container's network namespace drops packets from source port 27018.
- **Timing isolation**: decrypted data is queued in an unbounded buffer before being written to the Unix socket, so how fast (or whether) the container reads it has no effect on TCP timing observable from outside.
- **Container side**: the host directory `/persistent/input` is mounted at `/persistent/input` in the container and owned by the container's root user. The searcher's process must create and listen on `/persistent/input/input.sock`; the proxy connects to it once per inbound TLS connection and fails the connection if the socket is absent.
- **Availability**: the proxy starts after the persistent disk is unlocked, so the channel is live only after `initialize`.

Client workflow, using the tooling shipped in the [input-only-proxy repository](https://github.com/flashbots/input-only-proxy):

```bash
git clone https://github.com/flashbots/input-only-proxy.git
cd input-only-proxy

# 1. Derive a TLS client certificate from the same SSH key you registered (one time)
./scripts/ssh_to_tls_cert.py ~/.ssh/id_mldsa44_ed25519 client-cert.pem

# 2. Fetch and pin the server certificate over the (attested) control plane
ssh -i ~/.ssh/id_mldsa44_ed25519 searcher@<machine IP> input-cert > server.crt

# 3. Connect, verifying the server certificate; the example client is an
#    interactive prompt that sends each line you type into the container
cargo run --example tls_client -- <machine IP>:27018 client-cert.pem server.crt
```

The example client is for testing the channel end to end. For real transfers, use any TLS 1.3 client that supports `X25519MLKEM768` and ML-DSA certificates, presents `client-cert.pem` and trusts `server.crt`, and write your payload to the connection.

### **logrotate**

The image is configured to automatically delete logs that are more than 5 days old to limit resource usage. How it works:

- Any file ending in `.log` in `/var/log/searcher/` (which maps to `/persistent/searcher_logs/` on the host) will be rotated daily. Log files are truncated and compressed copies are kept for 5 days.

    ```bash
    root@6d9ced6e8a16:~# ls /var/log/searcher
    bob.log  bob.log-20250127.gz
    ```

- The delayed log file (`/persistent/delayed_logs/output.log`) that searchers read via SSH commands is also rotated daily, meaning you can only see logs from the current day when accessing them externally.

Developer Notes
-------------

### Service Order

1. Initialize network via `systemd-networkd.service`
2. Get searcher key from LUKS partition or wait for key on port 8080 (**name:** `wait-for-key.service`) (**after:** `network-online.target`)
3. Setup firewall (**name:** `searcher-firewall.service`) (**after:** `network-online.target`)
4. Start the control-plane OpenSSH server for `initialize`, `toggle`, etc. (**name:** `ssh.service`) (**after:** `wait-for-key.service`, `searcher-firewall.service`)
5. Open a log socket and forward text from it to the delayed log file after 300s (**name:** searcher-log-reader.service) (**after:** `/persistent` is mounted)
6. Write new text in `bob.log` to the log socket (**name:** searcher-log-writer.service) (**after:** searcher-log-reader.service)
7. Lighthouse (**name:** `lighthouse.service`) (**after:** `/persistent` is mounted)
8. Start the podman container (**name:** `searcher-container.service`) (**after:** `ssh.service`, `lighthouse.service`, `searcher-firewall.service`, `/persistent` is mounted)
9. SSH pubkey server (**name:** `ssh-pubkey-server.service`) (**after:** `ssh.service`) — starts at boot and no longer waits for `searcher-container.service`, so `/pubkey` serves the host (control-plane) key before disk init. The container key is generated on the guest OS by `searcher-container.service` (the container only gets a read-only mount of it, so it cannot influence what `/pubkey` serves) and is served by `/pubkey` lazily once it exists.
10. TDX attestation provider (`attestation-provider-server.service`) — runs as root with access to the local TDX quote interface. It accepts requests over `/run/attestation-provider/attestation.sock`, which the dedicated `attestation-provider` group can access.
11. Attested TLS proxy (`attested-tls-proxy.service`) — runs as an unprivileged user after the SSH pubkey server and once the provider socket accepts connections. The attested `:8745` channel is available after key registration, before the searcher's first SSH.

The provider runs without IP networking.

### Testing

```shell
ssh-keygen -t mldsa44-ed25519
curl --data-binary @/root/.ssh/id_mldsa44_ed25519.pub http://localhost:8080
sleep 1
# start here if recovering existing persistent disk (assumes searcher key is in /root/.ssh)
ssh -4 -i /root/.ssh/id_mldsa44_ed25519 searcher@127.0.0.1 initialize
journalctl -fu searcher-container
ssh -4 -i /root/.ssh/id_mldsa44_ed25519 -p 10022 root@127.0.0.1
ssh -4 -i /root/.ssh/id_mldsa44_ed25519 searcher@127.0.0.1 toggle
```

### Security

Flashbots may temporarily pause orderflow to a TEE searcher instance if we identify a security issue that may affect the host configuration or running instance. This is a precautionary measure while we investigate, assess impact, and prepare mitigations, and does not necessarily mean that the searcher instance, data, or credentials were compromised. During a pause, transaction streaming may be disabled and login access may be unavailable until the instance is remediated or migrated to an updated image. Once remediation is complete, Flashbots will share next steps for restoring access and safely resuming order flow.
