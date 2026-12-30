"""First-boot integration tests for the flashbox-l1 production image.

Runs against the ephemeral TDX VM deployed by the workflow. Tests follow
the real first-boot chain, which gates almost everything behind key
registration (ssh.service Requires=wait-for-key, ssh-pubkey-server and
attested-tls-proxy sit behind ssh.service):

    wait-for-key (8080) -> push key -> ssh.service (22)
        -> ssh-pubkey-server -> attested-tls-proxy (8745)
        -> initialize -> /persistent -> searcher container

So the order here is load-bearing: attestation is only reachable AFTER
the key push, and a failure cascades into the tests below it by design.
The last test reboots the VM and unlocks the same disk again.
"""

import json
import os
import secrets
import subprocess
import time

import pytest
import requests

from conftest import (DATA_SSH_PORT, SSH_BIN, SSH_KEYGEN_BIN, SSH_OPTS,
                      wait_for_port)

KEY_REGISTER_PORT = 8080
ATTESTATION_PORT = 8745
PROXY_LISTEN = "127.0.0.1:18080"
RETH_VERSION = "v2.5.2"
RETH_ARCHIVE_SHA256 = \
    "e360895ac51b351ff0c44573f0f619bb1e7c3ff2df55502af1190c14c9b5ef6d"


def attestation_diagnostics(vm_ip, tmp_path):
    """Return the expected policy and the measurements reported by the VM."""
    actual_path = tmp_path / "actual_measurements.json"
    try:
        result = subprocess.run(
            [
                os.environ["PROXY_CLIENT"], "get-tls-cert",
                "--allowed-remote-attestation-type", "gcp-tdx",
                "--allow-self-signed",
                "--out-measurements", str(actual_path),
                f"{vm_ip}:{ATTESTATION_PORT}",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=120,
        )
        diagnostic_error = result.stderr.strip() or "<none>"
    except subprocess.TimeoutExpired:
        diagnostic_error = "diagnostic attestation timed out after 120 seconds"

    with open(os.environ["MEASUREMENTS_DCAP"]) as expected_file:
        expected = expected_file.read()
    actual = actual_path.read_text() if actual_path.exists() else "<unavailable>"

    return (
        f"expected portable policy:\n{expected}\n"
        f"actual GCP-TDX measurements:\n{actual}\n"
        f"diagnostic stderr:\n{diagnostic_error}"
    )


def fetch_attested_host_keys(vm_ip, tmp_path):
    """Fetch SSH host keys only after the VM quote passes verification."""
    proxy = subprocess.Popen(
        [
            os.environ["PROXY_CLIENT"], "client",
            "--client-attestation-type", "none",
            "--log-debug",
            "--listen-addr", PROXY_LISTEN,
            "--measurements-file", os.environ["MEASUREMENTS_DCAP"],
            "--allow-self-signed",
            f"{vm_ip}:{ATTESTATION_PORT}",
        ],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    try:
        resp = None
        for _ in range(30):
            if proxy.poll() is not None:
                break
            try:
                resp = requests.get(f"http://{PROXY_LISTEN}/pubkey", timeout=10)
                break
            except requests.ConnectionError:
                time.sleep(2)
        if proxy.poll() is not None:
            out = proxy.stdout.read().decode(errors="replace")
            details = attestation_diagnostics(vm_ip, tmp_path)
            print(f"attestation client exited:\n{out}\n{details}", flush=True)
            pytest.fail(
                f"attestation client exited:\n{out}\n"
                f"{details}",
                pytrace=False,
            )
        assert resp is not None, "proxy client never started listening"
        if "X-Flashbots-Measurement" not in resp.headers:
            details = attestation_diagnostics(vm_ip, tmp_path)
            print(
                f"quote did not verify against expected measurements\n{details}",
                flush=True,
            )
            pytest.fail(
                f"quote did not verify against expected measurements\n{details}",
                pytrace=False,
            )
        assert resp.status_code == 200, \
            f"attested /pubkey returned HTTP {resp.status_code}: {resp.text}"

        host_keys = [line.strip() for line in resp.text.splitlines()
                     if line.strip()]
        assert host_keys and all(
            key.split()[0] == "ssh-mldsa44-ed25519" for key in host_keys
        ), f"attested /pubkey must serve only ssh-mldsa44-ed25519 host keys: {resp.text!r}"
        return host_keys
    finally:
        proxy.kill()


def assert_classical_kex_refused(vm_ip, port):
    # Both SSH servers accept only post-quantum hybrid key exchange. ssh logs
    # the refusal at INFO and uses the first LogLevel it gets, so this one
    # goes before SSH_OPTS (LogLevel=ERROR).
    result = subprocess.run(
        [SSH_BIN, "-o", "LogLevel=INFO", *SSH_OPTS,
         "-o", "KexAlgorithms=curve25519-sha256",
         "-o", "UserKnownHostsFile=/dev/null", "-p", str(port),
         f"searcher@{vm_ip}", "true"],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode != 0 and \
        "no matching key exchange method" in result.stderr, \
        f"port {port} accepted classical key exchange: {result.stderr!r}"


def test_deploy(vm_ip):
    # wait-for-key's HTTP server is the first externally visible signal
    # that the image booted; 8745 stays closed until a key is registered.
    # Short timeout on purpose: the long boot wait happens outside pytest
    # (workflow polls 8080 before running the suite)
    assert wait_for_port(vm_ip, KEY_REGISTER_PORT, timeout=5, interval=5), \
        "tdx-init key server (8080) never came up"


def test_classical_key_refused(vm_ip, tmp_path):
    keyfile = tmp_path / "id_ed25519"
    subprocess.run(
        [SSH_KEYGEN_BIN, "-t", "ed25519", "-N", "", "-q", "-f", str(keyfile)],
        check=True,
    )
    resp = requests.post(
        f"http://{vm_ip}:{KEY_REGISTER_PORT}",
        data=(tmp_path / "id_ed25519.pub").read_text(),
        timeout=5,
    )
    assert resp.status_code == 400, \
        f"key server did not refuse an Ed25519 key: {resp.status_code} {resp.text}"


def test_push_key(vm_ip, searcher_key):
    resp = requests.post(
        f"http://{vm_ip}:{KEY_REGISTER_PORT}",
        data=searcher_key["pub_line"],
        timeout=5,
    )
    assert resp.status_code == 200, resp.text


def test_attest(vm_ip, tmp_path, known_hosts_file):
    # the key push releases wait-for-key, which lets ssh.service and then
    # attested-tls-proxy start. The port coming up validates the boot
    # chain, so that part stays a hard failure
    assert wait_for_port(vm_ip, ATTESTATION_PORT, timeout=60, interval=5), \
        "attested-tls-proxy (8745) did not come up after key registration"

    host_keys = fetch_attested_host_keys(vm_ip, tmp_path)
    known_hosts_file.write_text("".join(
        f"{vm_ip} {key}\n" for key in host_keys
    ))


def test_attestation_refuses_classical_kex(vm_ip):
    # attested-tls-proxy accepts only X25519MLKEM768. A client offering only
    # X25519 must get TLS alert 40 (handshake failure); a closed port or a
    # completed handshake produces no such alert, so neither can pass this.
    result = subprocess.run(
        ["openssl", "s_client", "-connect", f"{vm_ip}:{ATTESTATION_PORT}",
         "-tls1_3", "-groups", "X25519"],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30,
    )
    assert "alert number 40" in result.stderr, \
        f"8745 did not refuse classical key exchange: {result.stderr[-500:]!r}"


def test_control_plane_refuses_classical_kex(vm_ip):
    assert_classical_kex_refused(vm_ip, 22)


def test_initialize_disk(searchersh, disk_passphrase):
    before = searchersh("status")
    assert "not initialized" in (before.stdout + before.stderr).lower(), \
        "expected searchersh to refuse commands before initialize"

    # tdx-init prompts "Enter passphrase:" on stdin (the searcher's disk
    # encryption key); luksFormat + mkfs on the 50G data disk takes a while
    init = searchersh("initialize", timeout=300,
                      input_text=disk_passphrase + "\n")
    assert init.returncode == 0, init.stdout + init.stderr


@pytest.mark.dependency(name="container_ssh_ready")
def test_container_ssh_ready(vm_ip):
    # Podman's forwarding port opens before OpenSSH finishes installing.
    assert wait_for_port(vm_ip, DATA_SSH_PORT, timeout=120, interval=5,
                         banner_prefix=b"SSH-2.0-"), \
        f"searcher container SSH ({DATA_SSH_PORT}) sent no banner within 120 seconds"


@pytest.mark.dependency(depends=["container_ssh_ready"])
def test_container_refuses_classical_kex(vm_ip):
    assert_classical_kex_refused(vm_ip, DATA_SSH_PORT)


@pytest.mark.dependency(name="container_ssh", depends=["container_ssh_ready"])
def test_ssh_in(vm_ip, tmp_path, known_hosts_file, containersh):
    # The container's OpenSSH host key is generated on the guest OS when the
    # container starts, after disk initialization. Fetch /pubkey through
    # attested TLS again before trusting that new key.
    host_keys = fetch_attested_host_keys(vm_ip, tmp_path)
    with known_hosts_file.open("a") as known_hosts:
        known_hosts.writelines(
            f"[{vm_ip}]:{DATA_SSH_PORT} {key}\n" for key in host_keys
        )

    result = containersh("true")
    if result.returncode != 0:
        print(
            f"container SSH failed ({result.returncode}):\n"
            f"{result.stdout}{result.stderr}",
            flush=True,
        )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.dependency(depends=["container_ssh"])
def test_container_accepts_only_mldsa_keys(containersh):
    result = containersh(
        "/opt/flashbox-ssh/sbin/sshd -T 2>/dev/null"
        " | grep -iE '^(hostkeyalgorithms|pubkeyacceptedalgorithms) '")
    assert sorted(result.stdout.lower().splitlines()) == [
        "hostkeyalgorithms ssh-mldsa44-ed25519",
        "pubkeyacceptedalgorithms ssh-mldsa44-ed25519",
    ], f"container sshd accepts other key types: {result.stdout!r}"


@pytest.mark.dependency(depends=["container_ssh"])
def test_hostkey_dir_readonly(vm_ip, tmp_path, known_hosts_file, containersh):
    """A searcher must not be able to influence what /pubkey serves.

    ssh-pubkey-server (root on the guest OS) re-reads
    /etc/searcher/ssh_hostkey/host_key.pub on every request, and the attested
    :8745 endpoint is open in production mode. The key is therefore generated
    on the guest OS and the directory is bind-mounted read-only: with a
    writable mount, container root could publish arbitrary data through
    /pubkey (an egress bypass) or symlink the file at any host path.
    """
    hostkey_dir = "/etc/searcher/ssh_hostkey"

    result = containersh(
        "/opt/flashbox-ssh/sbin/sshd -T 2>/dev/null | grep -i '^hostkey '")
    assert result.stdout.lower().split() == ["hostkey", f"{hostkey_dir}/host_key"], \
        f"container sshd is not using the guest-OS key: {result.stdout!r}"

    for attempt in (
        f"touch {hostkey_dir}/x",
        f"sh -c 'echo junk > {hostkey_dir}/host_key.pub'",
        f"rm -f {hostkey_dir}/host_key.pub",
        f"ln -sf /etc/hostname {hostkey_dir}/host_key.pub",
        f"mount -o remount,rw {hostkey_dir}",
    ):
        result = containersh(attempt)
        assert result.returncode != 0, \
            f"container root could modify the served host key dir with: {attempt}"

    # What /pubkey serves is unchanged by the attempts and still matches the
    # key sshd presents (containersh uses StrictHostKeyChecking=yes).
    served = set(fetch_attested_host_keys(vm_ip, tmp_path))
    trusted = {
        line.split(maxsplit=1)[1].strip()
        for line in known_hosts_file.read_text().splitlines()
        if line.startswith(f"[{vm_ip}]:{DATA_SSH_PORT} ")
    }
    assert served == trusted, \
        f"attested /pubkey changed after write attempts: {served} != {trusted}"
    assert containersh("true").returncode == 0


@pytest.mark.dependency(depends=["container_ssh"])
def test_container_cannot_use_time_sync_egress(containersh):
    """The container must not reach the NTS key exchange port (tcp/4460).

    The host accepts tcp/4460 to any IP in ALWAYS_OUT so chronyd can do NTS.
    The container's traffic leaves through pasta as a host process and would
    match that rule, which is an egress channel to any host in production
    mode too, so the container netns drops the port. ALWAYS_OUT applies in
    every mode, so testing in maintenance mode is enough. The first
    connection is a control showing the container can connect at all; the
    second must be dropped. 162.159.200.123 is time.cloudflare.com, an NTS
    server chronyd itself uses.
    """
    probe = "timeout 8 bash -c 'exec 3<>/dev/tcp/{}' && echo CONNECTED || echo BLOCKED"

    control = containersh(probe.format("1.1.1.1/443"))
    assert control.stdout.strip() == "CONNECTED", control.stdout + control.stderr

    nts = containersh(probe.format("162.159.200.123/4460"))
    assert nts.stdout.strip() == "BLOCKED", \
        "container reached tcp/4460, which its netns should drop"


@pytest.mark.dependency(depends=["container_ssh"])
def test_lighthouse_syncing(containersh):
    deadline = time.monotonic() + 180
    snapshot = None
    while time.monotonic() < deadline:
        result = containersh(
            "grep -F '\"msg\":\"Slot timer\"' "
            "/var/log/lighthouse/beacon.log 2>/dev/null | tail -n 1"
        )
        if result.returncode == 0 and result.stdout.strip():
            snapshot = json.loads(result.stdout)
            if "Sync" in str(snapshot.get("sync_state", "")):
                break
        time.sleep(5)

    assert snapshot is not None, "Lighthouse produced no Slot timer sync status"
    assert "Sync" in str(snapshot.get("sync_state", "")), snapshot
    print(f"Lighthouse sync status: {json.dumps(snapshot, sort_keys=True)}")


@pytest.mark.dependency(name="reth_installed", depends=["container_ssh"])
def test_install_reth(containersh):
    archive = f"reth-{RETH_VERSION}-x86_64-unknown-linux-gnu.tar.gz"
    url = f"https://github.com/paradigmxyz/reth/releases/download/{RETH_VERSION}/{archive}"
    result = containersh(
        f"set -eu; "
        f"apt-get update -qq; "
        f"DEBIAN_FRONTEND=noninteractive apt-get install -y -qq curl ca-certificates; "
        f"curl -fsSL '{url}' -o /tmp/reth.tar.gz; "
        f"echo '{RETH_ARCHIVE_SHA256}  /tmp/reth.tar.gz' | sha256sum -c -; "
        f"tar -xzf /tmp/reth.tar.gz -C /usr/local/bin reth; "
        f"chmod 0755 /usr/local/bin/reth; "
        f"/usr/local/bin/reth --version; "
        f"nohup /usr/local/bin/reth node "
        f"--datadir /persistent/reth "
        f"--authrpc.jwtsecret /secrets/jwt.hex "
        f"--authrpc.addr 0.0.0.0 --authrpc.port 8551 "
        f"--http --http.addr 127.0.0.1 --http.api eth,net "
        f">>/var/log/searcher/bob.log 2>&1 </dev/null & "
        f"echo $! >/persistent/reth.pid",
        timeout=300,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert RETH_VERSION.removeprefix("v") in result.stdout, result.stdout


@pytest.mark.dependency(depends=["reth_installed"])
def test_reth_syncing(containersh):
    request = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "eth_syncing", "params": [],
    })
    deadline = time.monotonic() + 300
    last_response = None
    while time.monotonic() < deadline:
        result = containersh(
            "curl -fsS -H 'Content-Type: application/json' "
            f"--data '{request}' http://127.0.0.1:8545",
        )
        if result.returncode == 0:
            last_response = json.loads(result.stdout)
            if isinstance(last_response.get("result"), dict):
                break
        time.sleep(5)

    assert last_response is not None, "Reth JSON-RPC did not become available"
    assert isinstance(last_response.get("result"), dict), \
        f"Reth did not report active syncing: {last_response}"
    print(f"Reth sync status: {json.dumps(last_response['result'], sort_keys=True)}")


# Keep this test last: it reboots the VM, which stops everything started above.
@pytest.mark.dependency(depends=["container_ssh"])
def test_disk_lock_and_unlock(vm_ip, tmp_path, known_hosts_file, searchersh,
                              containersh, disk_passphrase):
    """A reboot locks the disk, and only the right passphrase unlocks it.

    test_initialize_disk covers formatting a new disk. This covers the other
    path in tdx-init: read the searcher key from the LUKS header, check the
    header MAC, then open, resize, fsck and mount the existing disk.
    """
    marker = secrets.token_hex(16)
    result = containersh(f"echo {marker} > /persistent/unlock-test && sync")
    assert result.returncode == 0, result.stdout + result.stderr

    reboot = searchersh("reboot")
    assert "Rebooting system" in reboot.stdout, reboot.stdout + reboot.stderr

    # ssh exits with 255 when it can't connect, and also when the host key has
    # changed. Every boot makes a new host key, so a fast reboot isn't missed.
    deadline = time.monotonic() + 300
    while searchersh("status").returncode != 255:
        assert time.monotonic() < deadline, "VM did not go down after reboot"
        time.sleep(2)

    # No key is pushed this time. 8745 comes up only after tdx-init has read
    # the key from the LUKS header.
    assert wait_for_port(vm_ip, ATTESTATION_PORT, timeout=600, interval=5), \
        "VM did not come back with the key from the LUKS header"
    known_hosts_file.write_text("".join(
        f"{vm_ip} {key}\n" for key in fetch_attested_host_keys(vm_ip, tmp_path)
    ))

    def assert_locked():
        status = searchersh("status")
        assert "not initialized" in (status.stdout + status.stderr).lower(), \
            f"disk is not locked: {status.stdout + status.stderr}"

    assert_locked()
    wrong = searchersh("initialize", timeout=300,
                       input_text=f"wrong-{disk_passphrase}\n")
    assert wrong.returncode != 0, "a wrong passphrase unlocked the disk"
    assert_locked()

    unlock = searchersh("initialize", timeout=300,
                        input_text=disk_passphrase + "\n")
    assert unlock.returncode == 0, unlock.stdout + unlock.stderr

    # The container also gets a new host key on every boot.
    assert wait_for_port(vm_ip, DATA_SSH_PORT, timeout=120, interval=5,
                         banner_prefix=b"SSH-2.0-"), \
        "searcher container did not start after unlocking the disk"
    with known_hosts_file.open("a") as known_hosts:
        known_hosts.writelines(
            f"[{vm_ip}]:{DATA_SSH_PORT} {key}\n"
            for key in fetch_attested_host_keys(vm_ip, tmp_path)
        )

    result = containersh("cat /persistent/unlock-test")
    assert result.stdout.strip() == marker, \
        f"data is missing after unlock: {result.stdout + result.stderr}"
