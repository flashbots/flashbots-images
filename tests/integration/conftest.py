import os
import pathlib
import secrets
import socket
import subprocess
import time

import pytest

# Post-quantum keys need OpenSSH 10.6 or newer; point these at it if the
# system ssh is older.
SSH_BIN = os.environ.get("SSH_BIN", "ssh")
SSH_KEYGEN_BIN = os.environ.get("SSH_KEYGEN_BIN", "ssh-keygen")

SSH_OPTS = [
    "-o", "BatchMode=yes",
    "-o", "ConnectTimeout=10",
    "-o", "IdentitiesOnly=yes",
    "-o", "LogLevel=ERROR",
]

DATA_SSH_PORT = 10022


def pytest_addoption(parser):
    parser.addoption(
        "--disruptive", action="store_true",
        help="also run the tests marked disruptive: they reboot the box, "
             "flood it, kill its router or edit its disk")


def pytest_collection_modifyitems(config, items):
    if config.getoption("--disruptive"):
        return
    for item in items:
        if item.get_closest_marker("disruptive"):
            item.add_marker(pytest.mark.skip(reason="needs --disruptive"))


@pytest.fixture(scope="session")
def vm_ip():
    return os.environ["VM_IP"]


@pytest.fixture(scope="session")
def searcher_key():
    """ssh-mldsa44-ed25519 keypair registered as the searcher key.

    Persisted across runs (default ~/.cache/flashbox-itest/id_mldsa44_ed25519,
    override with SEARCHER_KEY_FILE): push_key and initialize only work
    once per VM, but a saved key keeps ssh working on reruns against an
    already-claimed VM.
    """
    keyfile = pathlib.Path(os.environ.get(
        "SEARCHER_KEY_FILE",
        os.path.expanduser("~/.cache/flashbox-itest/id_mldsa44_ed25519"),
    ))
    if not keyfile.exists():
        keyfile.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [SSH_KEYGEN_BIN, "-t", "mldsa44-ed25519", "-N", "", "-q", "-f", str(keyfile)],
            check=True,
        )
    pub = keyfile.parent / (keyfile.name + ".pub")
    return {"private": str(keyfile), "pub_line": pub.read_text().strip()}


@pytest.fixture(scope="session")
def disk_passphrase():
    """Disk encryption passphrase, entered on initialize like a searcher would.

    Single token: tdx-init reads it with fmt.Scanln, which stops at spaces.
    """
    return secrets.token_hex(16)


@pytest.fixture(scope="session")
def known_hosts_file(tmp_path_factory):
    return tmp_path_factory.mktemp("ssh") / "known_hosts"


@pytest.fixture(scope="session")
def searchersh(vm_ip, searcher_key, known_hosts_file):
    """Run a searchersh menu command over the control-plane sshd."""

    def run(command, timeout=60, input_text=None):
        return subprocess.run(
            [SSH_BIN, *SSH_OPTS,
             "-o", "StrictHostKeyChecking=yes",
             "-o", f"UserKnownHostsFile={known_hosts_file}",
             "-i", searcher_key["private"],
             f"searcher@{vm_ip}", command],
            capture_output=True, text=True, timeout=timeout,
            input=input_text,
        )

    return run


@pytest.fixture(scope="session")
def containersh(vm_ip, searcher_key, known_hosts_file):
    """Run a command inside the searcher's container over OpenSSH."""

    def run(command, timeout=60):
        return subprocess.run(
            [SSH_BIN, *SSH_OPTS,
             "-o", "StrictHostKeyChecking=yes",
             "-o", f"UserKnownHostsFile={known_hosts_file}",
             "-p", str(DATA_SSH_PORT),
             "-i", searcher_key["private"],
             f"root@{vm_ip}", command],
            capture_output=True, text=True, timeout=timeout,
        )

    return run


def wait_for_port(ip, port, timeout=900, interval=10, banner_prefix=None):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((ip, port), timeout=5) as connection:
                if banner_prefix is None:
                    return True
                with connection.makefile("rb") as stream:
                    banner = stream.readline(255)
                if banner.startswith(banner_prefix) and banner.endswith(b"\n"):
                    return True
        except OSError:
            pass
        time.sleep(interval)
    return False
