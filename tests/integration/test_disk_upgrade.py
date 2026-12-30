"""Upgrade test: a disk set up on an older release must open on the new image.

An upgrade replaces the VM but keeps the data disk, so a new image has to
unlock disks that older images formatted. cryptsetup 2.8.9, for example, checks
LUKS headers more strictly than 2.8.8.

This needs its own VM, booted from the older release with an empty disk, so it
only runs when the workflow sets these, on top of what test_flashbox_l1.py uses:

  SWAP_IMAGE_CMD         replaces the VM with one that runs the image under
                         test, and keeps the data disk and the IP
  OLD_MEASUREMENTS_DCAP  expected measurements of the older release
"""

import os
import shlex
import subprocess

import pytest
import requests

from conftest import DATA_SSH_PORT, wait_for_port
from test_flashbox_l1 import (ATTESTATION_PORT, KEY_REGISTER_PORT,
                              fetch_attested_host_keys)

pytestmark = pytest.mark.skipif(
    "SWAP_IMAGE_CMD" not in os.environ,
    reason="needs a VM on an older release (SWAP_IMAGE_CMD is not set)",
)

TEST_FILE = "/persistent/upgrade-test"


@pytest.fixture(scope="module")
def saved():
    """What the old release wrote, for comparison on the new image."""
    return {}


def connect(vm_ip, tmp_path, known_hosts_file, searchersh):
    """Attest a freshly booted VM, trust its host key, check the disk is locked."""
    if not wait_for_port(vm_ip, ATTESTATION_PORT, timeout=900, interval=5):
        # tdx-init asks for a key only when it finds no LUKS header.
        assert not wait_for_port(vm_ip, KEY_REGISTER_PORT, timeout=5, interval=5), \
            "the image doesn't recognize the disk, initialize would reformat it"
        pytest.fail("attested-tls-proxy (8745) did not come up")
    known_hosts_file.write_text("".join(
        f"{vm_ip} {key}\n" for key in fetch_attested_host_keys(vm_ip, tmp_path)
    ))
    status = searchersh("status")
    assert "not initialized" in status.stderr.lower(), \
        f"disk is not locked after boot: {status.stdout + status.stderr}"


def initialize(vm_ip, tmp_path, known_hosts_file, searchersh, passphrase):
    """Format or unlock the disk, then trust the container's host key."""
    result = searchersh("initialize", timeout=300, input_text=passphrase + "\n")
    assert result.returncode == 0, result.stdout + result.stderr
    assert wait_for_port(vm_ip, DATA_SSH_PORT, timeout=120, interval=5,
                         banner_prefix=b"SSH-2.0-"), \
        "searcher container did not start after initialize"
    with known_hosts_file.open("a") as known_hosts:
        known_hosts.writelines(
            f"[{vm_ip}]:{DATA_SSH_PORT} {key}\n"
            for key in fetch_attested_host_keys(vm_ip, tmp_path)
        )


@pytest.mark.dependency(name="old_disk")
def test_set_up_disk_on_old_release(vm_ip, tmp_path, monkeypatch, searcher_key,
                                    known_hosts_file, searchersh, containersh,
                                    disk_passphrase, saved):
    monkeypatch.setenv("MEASUREMENTS_DCAP", os.environ["OLD_MEASUREMENTS_DCAP"])

    resp = requests.post(f"http://{vm_ip}:{KEY_REGISTER_PORT}",
                         data=searcher_key["pub_line"], timeout=5)
    assert resp.status_code == 200, resp.text

    connect(vm_ip, tmp_path, known_hosts_file, searchersh)
    initialize(vm_ip, tmp_path, known_hosts_file, searchersh, disk_passphrase)

    result = containersh(f"head -c 1M /dev/urandom > {TEST_FILE} && sync && "
                         f"sha256sum {TEST_FILE}")
    assert result.returncode == 0, result.stdout + result.stderr
    saved["sha256sum"] = result.stdout


@pytest.mark.dependency(name="swapped", depends=["old_disk"])
def test_swap_image():
    subprocess.run(shlex.split(os.environ["SWAP_IMAGE_CMD"]),
                   check=True, timeout=1800)


@pytest.mark.dependency(depends=["swapped"])
def test_unlock_old_disk_on_new_image(vm_ip, tmp_path, known_hosts_file,
                                      searchersh, containersh, disk_passphrase,
                                      saved):
    # No key is pushed here: 8745 opens only after tdx-init has read the key
    # from the old disk's LUKS header, so an empty disk can't pass.
    connect(vm_ip, tmp_path, known_hosts_file, searchersh)

    wrong = searchersh("initialize", timeout=300,
                       input_text=f"wrong-{disk_passphrase}\n")
    assert "MAC verification failed" in wrong.stderr, \
        f"wrong passphrase was not refused: {wrong.stdout + wrong.stderr}"

    initialize(vm_ip, tmp_path, known_hosts_file, searchersh, disk_passphrase)

    result = containersh(f"sha256sum {TEST_FILE}")
    assert result.stdout == saved["sha256sum"], \
        f"data changed in the upgrade: {result.stdout + result.stderr}"
