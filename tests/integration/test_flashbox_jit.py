"""Boot tests for the flashbox-jit image, on a box that has just been deployed.

Nothing here contacts a machine unless the inputs in INPUTS are set; a test
without its inputs is skipped, with their names as the reason.

    pytest test_flashbox_jit.py                 # leaves the box in maintenance
    pytest test_flashbox_jit.py --disruptive    # also reboots it, floods it, ...

One session per box: the key is registered once, and the disk's passphrase is
new in every session. The order of the tests matters. Each return from
production to maintenance takes 5 minutes, so tests share a stay in production
where they can. The session ends by returning the box to maintenance.
"""

import contextlib
import gzip
import hashlib
import io
import json
import os
import pathlib
import re
import secrets
import shlex
import socket
import struct
import subprocess
import threading
import time

import pytest

from conftest import DATA_SSH_PORT, SSH_BIN, SSH_OPTS, wait_for_port
from test_flashbox_l1 import (  # noqa: F401: the first boot, collected here too
    ATTESTATION_PORT, RETH_ARCHIVE_SHA256, RETH_VERSION, test_deploy,
    test_classical_key_refused, test_push_key, test_attest,
    test_initialize_disk, test_container_ssh_ready, test_ssh_in)

# Every input is an environment variable. Commands are split like a shell does.
INPUTS = {
    # Needed by every test
    "VM_IP": "address of a box that booted the image under test and has no key yet",
    "PROXY_CLIENT": "attested-tls-proxy program, the version the image uses",
    "MEASUREMENTS_DCAP": "the image's build/measurements-gcp.json",
    "FLASHBOX_JIT_ROUTER": "the router binary that the image pins",
    # Needed by some
    "FLASHBOX_JIT_START_SH":
        "start.sh for the container that brings up a synced reth; the default "
        "one starts an empty reth, with which the router never gets ready",
    "FLASHBOX_JIT_BUILDER":
        "SSH destination of a host whose address is on the image's builder "
        "list. This machine's own address must not be on it",
    "FLASHBOX_JIT_BUILDER_CERT": "PEM certificate with a key in JIT_BUILDER_KEYS",
    "FLASHBOX_JIT_BUILDER_KEY": "PEM private key of that certificate",
    "FLASHBOX_JIT_ROUTE":
        "command that sends the router one order, called with "
        "<host:port> <0x order id>",
    "FLASHBOX_JIT_BOX_CHECK": "command of the builders' box-check example",
    "FLASHBOX_JIT_IMAGE": "the image's .efi file",
    "FLASHBOX_JIT_HOST_SHELL":
        "command that runs the bash script on its stdin as root on the box "
        "itself (only an image built with the devtools profile has a login)",
    "FLASHBOX_JIT_DCAP_BOX":
        "address of a second box, not on GCP, with the same image and a key",
    "FLASHBOX_JIT_DISK_HOOK":
        "command that runs a bash script as root on a Linux host with "
        "cryptsetup, with DISK set to a block device and its stdin passed on. "
        "'HOOK snapshot SCRIPT ARG...': DISK is a copy of the box's data disk, "
        "taken at once. 'HOOK offline SCRIPT ARG...': the box is shut down, "
        "DISK is its data disk, and the box boots again at the same address",
    "FLASHBOX_JIT_LOCATION": "location to choose, staging-us if not set",
}
LOCATION = os.environ.get("FLASHBOX_JIT_LOCATION", "staging-us")

# A misspelt name would only show as a skipped test.
unknown = [name for name in os.environ
           if name.startswith("FLASHBOX_JIT_") and name not in INPUTS]
if unknown:
    raise RuntimeError(f"not in INPUTS: {', '.join(sorted(unknown))}")


def needs(*names):
    missing = [name for name in names if not os.environ.get(name)]
    return pytest.mark.skipif(
        bool(missing), reason=f"not set: {', '.join(missing)} (see INPUTS)")


pytestmark = needs("VM_IP", "PROXY_CLIENT", "MEASUREMENTS_DCAP",
                   "FLASHBOX_JIT_ROUTER")
after = pytest.mark.dependency
BUILDER = ("FLASHBOX_JIT_BUILDER", "FLASHBOX_JIT_BUILDER_CERT",
           "FLASHBOX_JIT_BUILDER_KEY")

GRPC_PORT = 50051
UPLOADS = "/persistent/jit-router"  # in the container
STATUS = "/run/jit-router-status/status"
FIREWALL_CONFIG = (pathlib.Path(__file__).parents[2]
                   / "modules/flashbox/flashbox-jit/mkosi.extra/etc/bob/firewall-config")

# reth lives in /persistent: the container is new after each boot. The port
# mapping only reaches a reth that listens on all addresses in the container.
START_SH = f"""#!/bin/bash
set -euo pipefail
exec >>/var/log/searcher/reth.log 2>&1
reth=/persistent/reth-{RETH_VERSION}
if [[ ! -x $reth ]]; then
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    apt-get install -y -qq curl ca-certificates
    archive="reth-{RETH_VERSION}-x86_64-unknown-linux-gnu.tar.gz"
    curl -fsSL "https://github.com/paradigmxyz/reth/releases/download/{RETH_VERSION}/$archive" -o /tmp/reth.tar.gz
    echo '{RETH_ARCHIVE_SHA256}  /tmp/reth.tar.gz' | sha256sum -c -
    tar -xzf /tmp/reth.tar.gz -C /tmp reth
    install -m 0755 /tmp/reth "$reth.new"
    mv "$reth.new" "$reth"
fi
exec "$reth" node --datadir /persistent/reth \\
    --authrpc.jwtsecret /secrets/jwt.hex --authrpc.addr 0.0.0.0 --authrpc.port 8551 \\
    --http --http.addr 0.0.0.0 --http.port 8545 --http.api eth,net
"""

# For the disk hook. They read the passphrase from stdin.
OPEN_DISK = """#!/bin/bash
set -euo pipefail
IFS= read -r passphrase
name=flashbox-itest-$$
dir=$(mktemp -d)
trap 'umount "$dir" 2>/dev/null || true; cryptsetup close "$name" 2>/dev/null || true; rmdir "$dir"' EXIT
"""
SEARCH_DISK = OPEN_DISK + """
# Searches the whole decrypted device, deleted files and the journal included.
# Prints "<string> <times found>" for each argument.
printf %s "$passphrase" | cryptsetup open --readonly "$DISK" "$name"
for string; do
    # grep exits with 1 if there is no match, and with 2 on an error.
    count=$({ grep -z -a -o -F -e "$string" "/dev/mapper/$name" || (($? == 1)); } | tr '\\0' '\\n' | wc -l)
    echo "$string $count"
done
"""
ADD_LINK = OPEN_DISK + """
printf %s "$passphrase" | cryptsetup open "$DISK" "$name"
mount "/dev/mapper/$name" "$dir"
ln -s /etc "$dir/$1"
"""
REMOVE_LINK = OPEN_DISK + """
printf %s "$passphrase" | cryptsetup open "$DISK" "$name"
mount "/dev/mapper/$name" "$dir"
rm -- "$dir/$1"
"""


# --- helpers ---------------------------------------------------------------

def parse_status(text):
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


def seconds_to_wait(text):
    match = re.search(r"Must wait (\d+) more seconds", text)
    return int(match[1]) if match else None


def other_measurements(policy):
    """The same policy for an image with another kernel command line, initrd..."""
    changed = json.loads(json.dumps(policy))
    for record in changed:
        hashes = record["dcap_image_hashes"]
        for name, value in hashes.items():
            if isinstance(value, str):
                hashes[name] = value[:-1] + ("0" if value[-1] != "0" else "1")
            elif isinstance(value, list):
                hashes[name] = value[::-1]
    return changed


def firewall_values(*names):
    """Variables of the image's firewall-config, evaluated without iptables."""
    stubs = "iptables() { :; }; accept_dst_port() { :; }; " \
            "accept_dst_ip_port() { :; }; accept_src_ip_dst_port() { :; }; "
    chains = " ".join(f"CHAIN_{chain}=x" for chain in (
        "ALWAYS_IN", "ALWAYS_OUT", "MAINTENANCE_IN", "MAINTENANCE_OUT",
        "PRODUCTION_IN", "PRODUCTION_OUT"))
    prints = "; ".join(f'echo "${name}"' for name in names)
    result = subprocess.run(
        ["sh", "-c", f'{stubs} {chains}; . "$1"; {prints}', "sh",
         str(FIREWALL_CONFIG)],
        capture_output=True, text=True, check=True)
    return [line.split(",") for line in result.stdout.splitlines()]


def kernel_config(efi):
    """The .config inside a unified kernel image. It has no /proc/config.gz."""
    pe = struct.unpack_from("<I", efi, 0x3C)[0]
    count, = struct.unpack_from("<H", efi, pe + 6)
    table = pe + 24 + struct.unpack_from("<H", efi, pe + 20)[0]
    for entry in range(table, table + 40 * count, 40):
        if efi[entry:entry + 8] == b".linux\0\0":
            size, _, _, start = struct.unpack_from("<IIII", efi, entry + 8)
            kernel = efi[start:start + size]
            break
    else:
        raise ValueError("no .linux section")
    offset, length = struct.unpack_from("<II", kernel, 0x248)
    offset += (kernel[0x1F1] + 1) * 512
    payload = kernel[offset:offset + length]
    assert payload[:4] == b"\x28\xb5\x2f\xfd", "the kernel isn't zstd-compressed"
    # The payload's last 4 bytes are the uncompressed size, not zstd data.
    vmlinux = subprocess.run(["zstd", "-dc"], input=payload[:-4],
                             capture_output=True, check=True).stdout
    start = vmlinux.index(b"IKCFG_ST") + 8
    end = vmlinux.index(b"IKCFG_ED", start)
    with gzip.GzipFile(fileobj=io.BytesIO(vmlinux[start:end])) as config:
        return config.read().decode()


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Http2:
    """Just enough HTTP/2 to see that a gRPC server answers on a connection. A
    thread answers the server's keepalive, so that it doesn't close an idle one."""

    PREFACE = b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n"
    SETTINGS, PING, ACK = 4, 6, 1

    def __init__(self, port, timeout=60):
        self.changed = threading.Condition()
        self.answers = set()
        self.ended = None  # why, once the other side closed the connection
        self.last_frame = time.monotonic()
        self.sock = socket.create_connection(("127.0.0.1", port), timeout)
        try:
            self.send(self.PREFACE + self.frame(self.SETTINGS))
            kind, _, _ = self.read()
            if kind != self.SETTINGS:
                raise ConnectionError(f"first frame has type {kind}")
            self.send(self.frame(self.SETTINGS, self.ACK))
            self.sock.settimeout(None)
        except BaseException:
            self.sock.close()
            raise
        self.reader = threading.Thread(target=self.receive, daemon=True)
        self.reader.start()

    @staticmethod
    def frame(kind, flags=0, payload=b""):
        return struct.pack(">I", len(payload))[1:] + \
            struct.pack(">BBI", kind, flags, 0) + payload

    def send(self, data):
        with self.changed:  # one frame at a time
            self.sock.sendall(data)

    def exactly(self, count):
        data = b""
        while len(data) < count:
            part = self.sock.recv(count - len(data))
            if not part:
                raise ConnectionError("closed by the other side")
            data += part
        return data

    def read(self):
        header = self.exactly(9)
        return header[3], header[4], \
            self.exactly(int.from_bytes(header[:3], "big"))

    def receive(self):
        try:
            while True:
                kind, flags, payload = self.read()
                if kind in (self.PING, self.SETTINGS) and not flags & self.ACK:
                    answer = payload if kind == self.PING else b""
                    self.send(self.frame(kind, self.ACK, answer))
                with self.changed:
                    self.last_frame = time.monotonic()
                    if kind == self.PING and flags & self.ACK:
                        self.answers.add(payload)
                    self.changed.notify_all()
        except OSError as error:
            with self.changed:
                self.ended = error
                self.changed.notify_all()

    def ping(self, timeout=10):
        """Raises TimeoutError on silence, ConnectionError on a closed connection."""
        payload = secrets.token_bytes(8)
        if self.ended is None:
            self.send(self.frame(self.PING, 0, payload))
        with self.changed:
            self.changed.wait_for(
                lambda: self.ended or payload in self.answers, timeout)
            if payload in self.answers:
                return
            if self.ended:
                raise ConnectionError(f"the connection ended: {self.ended}")
            raise TimeoutError(f"no answer in {timeout} s")

    def close(self):
        with contextlib.suppress(OSError):
            self.sock.shutdown(socket.SHUT_RDWR)
        self.reader.join()
        self.sock.close()


class Tunnel:
    """The builders' tunnel client, whose connections leave from a listed host."""

    def __init__(self, tmp_path, policy, target=None):
        self.dir, self.policy, self.target = tmp_path, policy, target
        self.processes = []

    def __enter__(self):
        try:
            self.start()
        except BaseException:
            self.__exit__()
            raise
        return self

    def spawn(self, command, log):
        with open(log, "wb") as output:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                                       stdout=output, stderr=output)
        self.processes.append(process)
        return process

    def start(self):
        name = secrets.token_hex(4)
        self.log_file = self.dir / f"tunnel-{name}.log"
        target = self.target
        if target is None:
            forward = free_port()
            target = f"127.0.0.1:{forward}"
            self.wait_listening(self.spawn(
                [SSH_BIN, *SSH_OPTS, "-o", "IdentitiesOnly=no",
                 "-o", "ExitOnForwardFailure=yes", "-N", "-L",
                 f"{target}:{os.environ['VM_IP']}:{GRPC_PORT}",
                 os.environ["FLASHBOX_JIT_BUILDER"]],
                self.dir / f"ssh-{name}.log"), forward)
        policy_file = self.dir / f"policy-{name}.json"
        policy_file.write_text(json.dumps(self.policy))
        self.port = free_port()
        self.wait_listening(self.spawn(
            [os.environ["PROXY_CLIENT"], "tcp-tunnel-client",
             "--listen-addr", f"127.0.0.1:{self.port}",
             "--measurements-file", str(policy_file),
             "--allow-self-signed", "--client-attestation-type", "none",
             "--tls-private-key-path", os.environ["FLASHBOX_JIT_BUILDER_KEY"],
             "--tls-certificate-path", os.environ["FLASHBOX_JIT_BUILDER_CERT"],
             target], self.log_file), self.port)

    @staticmethod
    def wait_listening(process, port):
        """Waits without connecting: a connection would already be forwarded."""
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            assert process.poll() is None, f"{process.args[0]} exited"
            with socket.socket() as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    sock.bind(("127.0.0.1", port))
                except OSError:
                    return
            time.sleep(0.2)
        pytest.fail(f"{process.args[0]} doesn't listen after 30 s")

    def __exit__(self, *_):
        for process in reversed(self.processes):
            process.kill()
            process.wait()

    def log(self):
        return self.log_file.read_text(errors="replace")

    def connect(self, timeout=300):
        """An HTTP/2 connection to the router, which restarts every 10 s while
        it can't use reth."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                return Http2(self.port)
            except OSError as error:
                assert time.monotonic() < deadline, \
                    f"no connection to the router: {error}\n{self.log()}"
            time.sleep(1)


PROBE = "LC_ALL=C timeout 8 bash -c 'exec 3<>/dev/tcp/{}/{}' 2>&1; echo rc=$?"


class ProbeError(AssertionError):
    """The probe itself failed, so it says nothing about the port."""


def probe_result(output):
    """What PROBE printed: a dropped packet gives a timeout, a reject or a port
    without a listener a refusal."""
    message, _, code = output.strip().rpartition("rc=")
    if code == "0" and not message:
        return "open"
    if code == "124" and not message:
        return "timeout"
    if code == "1" and "Connection refused" in message:
        return "refused"
    raise ProbeError(f"the probe failed: {output!r}")


# The container's mounts, with the end of each one's path on the box.
MOUNTS = {
    "/": "/",
    "/persistent": "/searcher",
    "/var/log/searcher": "/searcher_logs",
    "/var/log/lighthouse": "/lighthouse_logs",
    "/run/jit-router-status": "/jit-router-status",
    "/etc/searcher/ssh_hostkey": "/ssh_hostkey",
    "/opt/flashbox-ssh": "/flashbox-ssh",
    "/tmp/searcher.conf": "/searcher-logrotate.conf",
    "/secrets/jwt.hex": "/jwt.hex",
    # podman's own
    "/etc/hosts": "/userdata/hosts",
    "/etc/hostname": "/userdata/hostname",
    "/etc/resolv.conf": "/userdata/resolv.conf",
    "/run/.containerenv": "/userdata/.containerenv",
    "/run/podman-init": "/catatonit",
}
DEVICES = {f"/{name}" for name in (
    "null", "zero", "full", "tty", "random", "urandom", "console")}


def unexpected_mounts(mountinfo):
    """The lines of a container's mountinfo that its setup doesn't explain."""
    def expected(line):
        left, right = line.split(" - ")
        source, target = left.split()[3:5]
        kind, _, options = right.split()[:3]
        if target in MOUNTS:
            return source.endswith(MOUNTS[target])
        if not target.startswith(("/dev", "/proc", "/sys")):
            return False
        if kind in ("proc", "sysfs", "devpts", "mqueue", "cgroup2"):
            return True
        # Single devices, a new /dev and /dev/shm, and empty covers.
        return kind in ("tmpfs", "devtmpfs") and (
            source in DEVICES
            or kind == "tmpfs" and source == "/"
            and (target in ("/dev", "/dev/shm") or "size=0k" in options.split(",")))

    return [line for line in mountinfo.splitlines() if not expected(line)]


# Goes into mounts, unlike with -xdev.
FIND_PRIVATE_FILES = (
    "find / \\( -path /proc -o -path /sys \\) -prune "
    "-o \\( -name bob.log -o -name attestation.sock \\) -print 2>/dev/null || true")


class Flood:
    """Opens attested connections to a server, far above its limit, until the
    end of the with block. The server makes a quote for each one that completes
    the TLS handshake."""

    PER_SECOND = 10
    PATIENCE = 10  # seconds until an unanswered connection counts as dropped
    # The client got the quote, and then couldn't or wouldn't verify it.
    ANSWERED = re.compile("DCAP verification|Attestation type not accepted")

    def __init__(self, directory, target):
        self.directory, self.target = directory, target
        self.answered = self.dropped = 0
        self.failed, self.running = [], []
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.thread.join()

    def run(self):
        try:
            for number in range(10**6):
                if self.stop.wait(1 / self.PER_SECOND):
                    return
                log = self.directory / f"flood-{number}.log"
                with open(log, "wb") as output:
                    # No real address for Intel's collateral: the quote is made
                    # anyway, and Intel's service isn't flooded too.
                    process = subprocess.Popen(
                        [os.environ["PROXY_CLIENT"], "get-tls-cert",
                         "--allowed-remote-attestation-type", "gcp-tdx",
                         "--allow-self-signed", "--pccs-url", "http://127.0.0.1:9",
                         self.target],
                        stdin=subprocess.DEVNULL, stdout=output, stderr=output)
                self.running.append((process, log, time.monotonic()))
                self.count()
        finally:
            for process, _, _ in self.running:
                process.kill()
                process.wait()

    def count(self):
        still = []
        for process, log, started in self.running:
            if process.poll() is not None:
                text = log.read_text(errors="replace")
                if self.ANSWERED.search(text):
                    self.answered += 1
                elif "timed out" in text:
                    self.dropped += 1
                else:
                    self.failed.append(text)
            elif time.monotonic() - started > self.PATIENCE:
                process.kill()
                process.wait()
                self.dropped += 1
            else:
                still.append((process, log, started))
        self.running = still


class Box:
    def __init__(self, ip, searchersh, containersh, private_key, known_hosts):
        self.ip, self.searchersh, self.containersh = ip, searchersh, containersh
        self.private_key, self.known_hosts = private_key, known_hosts
        self.toggled = self.builder_probe_works = False

    def run(self, command, timeout=60):
        result = self.containersh(command, timeout=timeout)
        assert result.returncode == 0, \
            f"{command}: {result.stdout}{result.stderr}"
        return result.stdout

    def put(self, content, path, mode="0644"):
        """Uploads under another name first: the box looks every 10 s."""
        path = shlex.quote(path)
        subprocess.run(
            [SSH_BIN, *SSH_OPTS, "-o", "StrictHostKeyChecking=yes",
             "-o", f"UserKnownHostsFile={self.known_hosts}",
             "-p", str(DATA_SSH_PORT), "-i", self.private_key,
             f"root@{self.ip}",
             f"cat >{path}.part && chmod {mode} {path}.part && mv {path}.part {path}"],
            input=content, check=True, timeout=900)

    def mode(self):
        result = self.searchersh("status")
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout.strip()

    def go_to(self, wanted):
        deadline = time.monotonic() + 420
        while (mode := self.mode()) != wanted:
            assert time.monotonic() < deadline, f"still in {mode}"
            self.toggled = True
            result = self.searchersh("toggle")
            output = result.stdout + result.stderr
            wait = seconds_to_wait(output)
            if wait is not None:
                time.sleep(wait + 1)
                continue
            assert result.returncode == 0, output
        if wanted == "maintenance":
            assert wait_for_port(self.ip, DATA_SSH_PORT, timeout=60, interval=2,
                                 banner_prefix=b"SSH-2.0-")

    def status(self):
        """Only in maintenance: production closes the container's SSH."""
        return parse_status(self.run(f"cat {STATUS}"))

    def wait_status(self, timeout=60, **wanted):
        deadline = time.monotonic() + timeout
        while True:
            status = self.status()
            if all(status.get(name) in (value if isinstance(value, tuple) else (value,))
                   for name, value in wanted.items()):
                return status
            assert time.monotonic() < deadline, f"{status}, wanted {wanted}"
            time.sleep(3)

    def probe_from_container(self, host, port):
        return probe_result(self.run(PROBE.format(host, port)))

    def probe_from_host(self, host, port):
        return probe_result(host_shell(PROBE.format(host, port)))

    def probe_from_builder(self, port=GRPC_PORT):
        if not self.builder_probe_works:
            self.builder_probe_works = True
            assert self.probe_from_builder(22) == "open", \
                "the builder's host can't reach the box's SSH port"
        result = subprocess.run(
            [SSH_BIN, *SSH_OPTS, "-o", "IdentitiesOnly=no",
             os.environ["FLASHBOX_JIT_BUILDER"], PROBE.format(self.ip, port)],
            capture_output=True, text=True, timeout=60, check=True)
        return probe_result(result.stdout)

    def wait_open_from_builder(self, timeout=300):
        deadline = time.monotonic() + timeout
        while (result := self.probe_from_builder()) != "open":
            assert time.monotonic() < deadline, f"{GRPC_PORT} is {result}"
            time.sleep(2)


@pytest.fixture(scope="session")
def box(vm_ip, searchersh, containersh, searcher_key, known_hosts_file):
    running = Box(vm_ip, searchersh, containersh, searcher_key["private"],
                  known_hosts_file)
    yield running
    if running.toggled:
        running.go_to("maintenance")


@pytest.fixture(scope="session")
def router_binary():
    return pathlib.Path(os.environ["FLASHBOX_JIT_ROUTER"]).read_bytes()


@pytest.fixture(scope="session")
def policy():
    return json.loads(pathlib.Path(os.environ["MEASUREMENTS_DCAP"]).read_text())


@pytest.fixture
def tunnel(tmp_path, policy):
    with Tunnel(tmp_path, policy) as running:
        yield running


def host_shell(script):
    result = subprocess.run(
        shlex.split(os.environ["FLASHBOX_JIT_HOST_SHELL"]), input=script,
        capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def disk_hook(tmp_path, action, script, passphrase, *arguments):
    script_file = tmp_path / "disk.sh"
    script_file.write_text(script)
    result = subprocess.run(
        [*shlex.split(os.environ["FLASHBOX_JIT_DISK_HOOK"]), action,
         str(script_file), *arguments],
        input=passphrase + "\n", capture_output=True, text=True, timeout=3600)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def verify_box_again(box, tmp_path):
    """After a boot: the host's SSH key is new, so attest before using it."""
    assert wait_for_port(box.ip, ATTESTATION_PORT, timeout=900, interval=5), \
        "8745 did not come back"
    test_attest(box.ip, tmp_path, box.known_hosts)


def bring_up(box, tmp_path, disk_passphrase):
    verify_box_again(box, tmp_path)
    result = box.searchersh("initialize", timeout=600,
                            input_text=disk_passphrase + "\n")
    assert result.returncode == 0, result.stdout + result.stderr
    test_container_ssh_ready(box.ip)
    test_ssh_in(box.ip, tmp_path, box.known_hosts, box.containersh)


# --- the image, in maintenance ---------------------------------------------

@needs("FLASHBOX_JIT_IMAGE")
def test_kernel_has_the_firewall_options():
    """A misspelt option only warns in the build, and a missing one fails when
    the firewall loads its rules."""
    config = kernel_config(
        pathlib.Path(os.environ["FLASHBOX_JIT_IMAGE"]).read_bytes()).splitlines()
    wanted = [f"CONFIG_NETFILTER_XT_MATCH_{name}=y" for name in (
        "OWNER", "LIMIT", "HASHLIMIT", "MULTIPORT", "CONNTRACK", "COMMENT")]
    wanted.append("CONFIG_IP_NF_TARGET_REJECT=y")
    assert not [option for option in wanted if option not in config]


@after(depends=["container_ssh"])
def test_attestation_type_is_not_none(vm_ip, tmp_path):
    """8745 and the router attest through the same provider. With no hardware it
    would answer `none`, which a client that names a type refuses."""
    result = subprocess.run(
        [os.environ["PROXY_CLIENT"], "get-tls-cert",
         "--allowed-remote-attestation-type", "gcp-tdx", "--allow-self-signed",
         "--out-measurements", str(tmp_path / "measurements.json"),
         f"{vm_ip}:{ATTESTATION_PORT}"],
        capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr


@after(depends=["container_ssh"])
def test_run_can_hold_and_execute_the_router(box):
    """The status directory is a mount of the host's /run. A noexec there would
    show here too, since a rootless container can't drop it."""
    line = next(line for line in box.run("cat /proc/self/mountinfo").splitlines()
                if line.split()[4] == "/run/jit-router-status")
    assert "noexec" not in re.split(r"[ ,]", line), line
    assert line.split(" - ")[1].split()[0] == "tmpfs", line
    size = int(box.run("df --output=size -B1 /run/jit-router-status").split()[1])
    # Two copies of the largest binary, and the raw log at its limit plus as
    # much again until the next trim.
    assert size >= 1536 * 1024 * 1024, f"/run has {size} bytes"


@after(name="settings", depends=["container_ssh"])
def test_start_reth_and_choose_the_location(box, router_binary):
    status = box.wait_status(disk="ok", router="stopped", code="12")
    assert status["sha256"] == hashlib.sha256(router_binary).hexdigest(), \
        "FLASHBOX_JIT_ROUTER is not the binary that the image pins"

    own = os.environ.get("FLASHBOX_JIT_START_SH")
    script = pathlib.Path(own).read_bytes() if own else START_SH.encode()
    box.put(script, "/persistent/start.sh", mode="0755")
    # The image runs it at each boot; this boot was before it existed.
    box.run("setsid /persistent/start.sh >/dev/null 2>&1 </dev/null &")

    box.run(f"mkdir -p {UPLOADS}")
    box.put(LOCATION.encode() + b"\n", f"{UPLOADS}/location")
    box.wait_status(router="stopped", code="10")


@needs("FLASHBOX_JIT_BUILDER")
@after(depends=["settings"])
def test_wrong_binary_never_listens(box, router_binary):
    """The real router with one more byte: it would listen if it were started."""
    pin = hashlib.sha256(router_binary).hexdigest()
    box.put(router_binary + b"\0", f"{UPLOADS}/{pin}")
    box.wait_status(router="stopped", code="11")
    box.run(f"test -f {UPLOADS}/{pin}")

    box.go_to("production")
    # Longer than the 10 s between two starts. Refused and not dropped: the
    # builder's packets reach the box, and nothing listens.
    for _ in range(8):
        assert box.probe_from_builder() == "refused"
        time.sleep(3)
    box.go_to("maintenance")
    box.wait_status(router="stopped", code="11")


@after(name="router", depends=["settings"])
def test_upload_starts_the_router_and_disappears(box, router_binary):
    pin = hashlib.sha256(router_binary).hexdigest()
    box.put(router_binary, f"{UPLOADS}/{pin}")
    status = box.wait_status(router=("not-ready", "ready"), code="0")
    assert status["location"] == LOCATION
    box.run(f"test ! -e {UPLOADS}/{pin}")


@needs("FLASHBOX_JIT_START_SH")
@after(name="router_ready", depends=["router"])
def test_router_gets_ready_with_a_synced_reth(box):
    box.wait_status(timeout=6 * 3600, router="ready", code="0")


@after(depends=["router"])
def test_container_cannot_reach_router_files_log_or_attestation_socket(box):
    assert not unexpected_mounts(box.run("cat /proc/self/mountinfo"))
    for path in ("/run/jit-router", "/run/jit-router-log",
                 "/run/attestation-provider", "/persistent/jit-router-verified",
                 "/etc/jit-router"):
        box.run(f"test ! -e {path}")
    # The control: the search finds a file of that name inside a mount.
    control = "/persistent/itest/attestation.sock"
    box.run(f"mkdir -p /persistent/itest && touch {control}")
    try:
        found = set(box.run(FIND_PRIVATE_FILES, timeout=300).split())
    finally:
        box.run("rm -r /persistent/itest")
    if os.environ.get("FLASHBOX_JIT_START_SH"):
        # It may write a log of that name to the container's own directory.
        found.discard("/var/log/searcher/bob.log")
    assert found == {control}

    for change in (f"touch {STATUS}", "touch /run/jit-router-status/x",
                   "mount -o remount,rw /run/jit-router-status"):
        assert box.containersh(change).returncode != 0, change


@needs("FLASHBOX_JIT_HOST_SHELL")
@after(depends=["router"])
def test_container_cannot_reach_8081_50051_or_8745(box):
    """Closed ports would look the same, so the box itself connects to them just
    before and just after. The router restarts while it can't use reth."""
    box.go_to("maintenance")
    ports = (8081, GRPC_PORT, ATTESTATION_PORT)
    # The control: 1.1.1.1 answers on 443 in maintenance.
    assert box.probe_from_container("1.1.1.1", 443) == "open"
    gateway = box.run("awk '$2 == \"00000000\" {print $3}' /proc/net/route "
                      "| head -n 1").strip()
    gateway = [socket.inet_ntoa(bytes.fromhex(gateway)[::-1])] if gateway else []

    def open_on_the_box(port):
        return box.probe_from_host("127.0.0.1", port) == "open"

    for port in ports:
        for host in sorted({"169.254.1.2", box.ip, *gateway}):
            deadline = time.monotonic() + 300
            while True:
                before = open_on_the_box(port)
                result = box.probe_from_container(host, port)
                assert result != "open", f"{host}:{port}"
                if before and open_on_the_box(port):
                    break
                assert time.monotonic() < deadline, \
                    f"{port} was not open on the box both before and after a probe"
                time.sleep(2)


@needs("FLASHBOX_JIT_HOST_SHELL")
@after(depends=["router"])
def test_container_cannot_reach_the_price_stream(box):
    box.go_to("maintenance")
    # A box without a working route fails here, or with a ProbeError below.
    assert box.probe_from_host("1.1.1.1", 443) == "open", "the box has no route"
    feeds, = firewall_values("PAMM_FEED_IPS")
    reachable = [feed for feed in feeds if box.probe_from_host(feed, 8645) == "open"]
    if not reachable:
        pytest.skip("the box has a route but no price stream answers it, so a "
                    "blocked container would prove nothing")
    for feed in reachable:
        assert box.probe_from_container(feed, 8645) == "timeout", feed


# --- the route port, in production -----------------------------------------

@needs("FLASHBOX_JIT_BUILDER")
@after(depends=["router"])
def test_route_port_closed_in_maintenance_and_stopped(box):
    box.go_to("maintenance")
    assert box.probe_from_builder() == "timeout"
    box.go_to("production")
    box.wait_open_from_builder()
    box.go_to("stopped")
    assert box.probe_from_builder() == "timeout"
    box.go_to("maintenance")
    assert box.probe_from_builder() == "timeout"


@needs("FLASHBOX_JIT_BUILDER")
@after(depends=["router"])
def test_route_port_open_only_to_listed_builders(box):
    box.go_to("production")
    box.wait_open_from_builder()
    with pytest.raises(TimeoutError):
        socket.create_connection((box.ip, GRPC_PORT), timeout=8)


@needs(*BUILDER)
@after(name="tunnel", depends=["router"])
def test_tunnel_client_connects_with_our_measurements(box, tunnel):
    box.go_to("production")
    tunnel.connect().close()


@needs(*BUILDER)
@after(depends=["tunnel"])
def test_tunnel_client_refuses_other_measurements(box, tmp_path, policy):
    box.go_to("production")
    with Tunnel(tmp_path, other_measurements(policy)) as other:
        deadline = time.monotonic() + 120
        while "Measurements not accepted" not in other.log():
            assert time.monotonic() < deadline, other.log()
            with pytest.raises(OSError):
                Http2(other.port)
            time.sleep(1)
    # The box itself still answers.
    with Tunnel(tmp_path, policy) as ours:
        ours.connect().close()


@needs("FLASHBOX_JIT_DCAP_BOX")
def test_dcap_tdx_box_is_refused(tmp_path, policy):
    """The policy accepts GCP only: the same image elsewhere is refused."""
    def verify(records):
        policy_file = tmp_path / "policy.json"
        policy_file.write_text(json.dumps(records))
        return subprocess.run(
            [os.environ["PROXY_CLIENT"], "get-tls-cert", "--allow-self-signed",
             "--measurements-file", str(policy_file),
             f"{os.environ['FLASHBOX_JIT_DCAP_BOX']}:{ATTESTATION_PORT}"],
            capture_output=True, text=True, timeout=120)

    assert {record["attestation_type"] for record in policy} == {"gcp-tdx"}
    control = verify([{**record, "attestation_type": "dcap-tdx"} for record in policy])
    assert control.returncode == 0, control.stderr
    refused = verify(policy)
    assert refused.returncode != 0
    assert "not accepted" in refused.stdout + refused.stderr, refused.stderr


@needs(*BUILDER, "FLASHBOX_JIT_START_SH", "FLASHBOX_JIT_BOX_CHECK")
@after(depends=["tunnel", "router_ready"])
def test_box_check_example_passes(box, tunnel, router_binary, searcher_key):
    box.go_to("production")
    tunnel.connect().close()
    key = " ".join(searcher_key["pub_line"].split()[:2])

    def check(sha256=hashlib.sha256(router_binary).hexdigest(), location=LOCATION,
              operator=hashlib.sha256(key.encode()).hexdigest()):
        return subprocess.run(
            [*shlex.split(os.environ["FLASHBOX_JIT_BOX_CHECK"]),
             "--url", f"http://127.0.0.1:{tunnel.port}",
             "--router-sha256", sha256, "--location", location,
             "--operator-key-sha256", operator],
            capture_output=True, text=True, timeout=120)

    right = check()
    assert right.returncode == 0, right.stdout + right.stderr
    for difference in ({"sha256": "0" * 64}, {"operator": "0" * 64},
                       {"location": "us" if LOCATION != "us" else "eu"}):
        wrong = check(**difference)
        assert wrong.returncode == 1, f"{difference}: {wrong.stdout}{wrong.stderr}"


@needs(*BUILDER, "FLASHBOX_JIT_START_SH", "FLASHBOX_JIT_ROUTE",
       "FLASHBOX_JIT_DISK_HOOK")
@after(depends=["tunnel", "router_ready"])
def test_raw_log_never_on_disk(box, tmp_path, policy, disk_passphrase):
    # The control: a string that is on the disk, so the search must find it.
    box.go_to("maintenance")
    control = secrets.token_hex(32)
    box.run(f"echo {control} >/persistent/itest-marker && sync /persistent/itest-marker")
    box.go_to("production")

    order = secrets.token_hex(32)
    with Tunnel(tmp_path, policy) as tunnel:
        tunnel.connect().close()
        sent = time.monotonic()
        subprocess.run([*shlex.split(os.environ["FLASHBOX_JIT_ROUTE"]),
                        f"127.0.0.1:{tunnel.port}", f"0x{order}"],
                       check=True, timeout=60)
    # The kernel writes file data to the disk within about 35 s.
    time.sleep(60)
    assert order not in box.searchersh("logs 100000").stdout
    assert time.monotonic() - sent < 200, "too late for the copy of the disk"
    # A copy taken after the 5 minutes would hold the order: that fails here,
    # and never passes by mistake.
    found = dict(line.split() for line in disk_hook(
        tmp_path, "snapshot", SEARCH_DISK, disk_passphrase, order,
        control).splitlines())
    assert int(found[control]) > 0, "the search doesn't find what is on the disk"
    assert found[order] == "0", "the order was on the disk within the 5 minutes"

    # And the order was logged at all.
    deadline = sent + 420
    while order not in box.searchersh("logs 100000", timeout=120).stdout:
        assert time.monotonic() < deadline, "the order never got to the delayed log"
        time.sleep(10)


@pytest.mark.disruptive
@needs(*BUILDER)
@after(depends=["tunnel"])
def test_flood_on_8745_does_not_block_a_builder(box, tmp_path, tunnel):
    """The builder's tunnel needs a quote from the same provider for each new
    connection. The flood comes from one address: the limit per address keeps it
    from using up the common one. Floods from many addresses are not covered."""
    box.go_to("production")
    tunnel.connect().close()
    connected, errors = 0, []
    with Flood(tmp_path, f"{box.ip}:{ATTESTATION_PORT}") as flood:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            # The router may be restarting, so not every try has to connect.
            try:
                Http2(tunnel.port, timeout=15).close()
                connected += 1
            except OSError as error:
                errors.append(error)
            time.sleep(1)
    print(f"flood: {flood.answered} answered, {flood.dropped} dropped, "
          f"{len(flood.failed)} failed; builder: {connected} connected, {errors}")
    assert flood.answered >= 10, \
        f"the flood got no quotes, so it was no load: {flood.failed[-1:]}"
    assert flood.dropped >= 10, "nothing was dropped, so this was no flood"
    assert connected >= 5, f"{errors}\n{tunnel.log()}"


@needs(*BUILDER, "FLASHBOX_JIT_START_SH")
@after(depends=["tunnel", "router_ready"])
def test_leaving_production_cuts_streams(box, tunnel):
    """The stream must go silent, not end. If the router closed it, or died, and
    the firewall let its packets out, the close would arrive here. The router
    gives up on a silent builder after about 4 s, and even that close must not
    arrive.

    From outside, a router that hangs at that very moment looks the same. The
    host shell, if there is one, rules that out: the box no longer tracks the
    connection, while it would go on tracking that of a hanging router."""
    def connections():
        if not os.environ.get("FLASHBOX_JIT_HOST_SHELL"):
            return None
        return host_shell(f"conntrack -L -p tcp --dport {GRPC_PORT} --state "
                          "ESTABLISHED 2>/dev/null").splitlines()

    box.go_to("production")
    stream = tunnel.connect()
    try:
        for _ in range(6):
            stream.ping()
            time.sleep(5)
        assert connections() != [], "the box doesn't list the open stream"

        box.go_to("stopped")
        time.sleep(10)
        with pytest.raises(TimeoutError):
            stream.ping(timeout=10)
        assert stream.ended is None, "the router closed it, not the firewall"
        assert time.monotonic() - stream.last_frame > 15
        # The way from the builder to the box still works.
        assert box.probe_from_builder(22) == "open"
        assert not connections()
    finally:
        stream.close()
    # By now the router has dropped the old stream itself, so only a new
    # connection says anything about the firewall.
    box.go_to("maintenance")
    assert box.probe_from_builder() == "timeout"


@pytest.mark.disruptive
@needs("FLASHBOX_JIT_HOST_SHELL")
@after(depends=["router"])
def test_paused_change_in_production_has_no_effect_even_after_a_crash(box):
    """The operator has no shell in production. A program they left in the
    container can still write the file, as uid 1000 on the host."""
    name = "ITEST_VENUE"
    pid = "systemctl show -P MainPID jit-router.service"
    box.go_to("maintenance")
    before = box.wait_status(code="0")["paused"]
    box.go_to("production")
    host_shell(f"echo {name} | setpriv --reuid=1000 --regid=1000 --clear-groups "
               "tee /persistent/searcher/jit-router/paused")
    time.sleep(25)  # two looks at the settings
    old = host_shell(pid).strip()
    host_shell("systemctl kill --signal=KILL jit-router.service")
    deadline = time.monotonic() + 60
    while (new := host_shell(pid).strip()) in (old, "0"):
        assert time.monotonic() < deadline, "the router did not start again"
        time.sleep(2)
    running = host_shell(f"tr '\\0' '\\n' </proc/{new}/environ").splitlines()
    assert f"JIT_OPERATOR_PAUSED={before}" in running

    # The control: the same file counts in maintenance.
    box.go_to("maintenance")
    try:
        box.wait_status(paused=name)
    finally:
        box.run(f"rm -f {UPLOADS}/paused")
    box.wait_status(paused="", code="0")


# --- boots -----------------------------------------------------------------

@pytest.mark.disruptive
@after(name="rebooted", depends=["router"])
def test_router_and_reth_return_after_reboot_and_initialize(box, tmp_path, disk_passphrase):
    box.go_to("maintenance")
    before = box.wait_status(code="0")
    box.searchersh("reboot")
    deadline = time.monotonic() + 300
    while wait_for_port(box.ip, 22, timeout=1, interval=1):
        assert time.monotonic() < deadline, "the box did not go down"
        time.sleep(1)
    bring_up(box, tmp_path, disk_passphrase)

    # No upload and no command: the binary and the settings are on the disk.
    status = box.wait_status(timeout=120, router=("not-ready", "ready"), code="0")
    assert (status["location"], status["paused"]) == \
        (before["location"], before["paused"])
    # start.sh runs without a command too.
    deadline = time.monotonic() + 300
    while box.probe_from_container("127.0.0.1", 8545) != "open":
        assert time.monotonic() < deadline, "reth did not come back"
        time.sleep(5)


@pytest.mark.disruptive
@needs("FLASHBOX_JIT_HOST_SHELL")
@after(depends=["rebooted"])
def test_start_script_does_not_hold_up_boot():
    """start.sh of the last boot is still running, as reth is in its foreground."""
    state = host_shell(
        "systemctl show -P ActiveState searcher-container.service")
    assert state.strip() == "active", state


@pytest.mark.disruptive
@needs("FLASHBOX_JIT_DISK_HOOK")
@after(depends=["router"])
def test_disk_edited_offline_with_a_symlink_stops_the_box(box, tmp_path, disk_passphrase):
    link = "itest-link"
    box.go_to("maintenance")
    disk_hook(tmp_path, "offline", ADD_LINK, disk_passphrase, link)
    try:
        verify_box_again(box, tmp_path)
        result = box.searchersh("initialize", timeout=600,
                                input_text=disk_passphrase + "\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not wait_for_port(box.ip, DATA_SSH_PORT, timeout=180, interval=5,
                                 banner_prefix=b"SSH-2.0-"), \
            "the container started on a disk with a symlink"
        assert box.mode() == "maintenance", "the box itself is down"
    finally:
        disk_hook(tmp_path, "offline", REMOVE_LINK, disk_passphrase, link)
    # The control: only the link kept it from starting.
    bring_up(box, tmp_path, disk_passphrase)
    box.wait_status(timeout=120, router=("not-ready", "ready"), code="0")
