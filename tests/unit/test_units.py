"""Which unit needs which, and the router's sandbox, read from the unit files."""

import pytest
from test_watch import unit


def words(name, section, key):
    values = unit(name)[section].get(key, "")
    return set(values.split())


# The disk is checked before anything uses it, and a refused disk stops them all.
@pytest.mark.parametrize(
    "name",
    [
        "jit-router.service", "searcher-container.service", "lighthouse.service",
        "delay-pipe.service", "logrotate.service",
    ],
)  # fmt: skip
def test_nothing_uses_the_disk_before_its_check(name):
    assert "jit-disk-check.service" in words(name, "Unit", "Requires")
    assert "jit-disk-check.service" in words(name, "Unit", "After")


def test_the_check_waits_for_the_disk():
    assert "persistent-mount.service" in words("jit-disk-check.service", "Unit", "Requires")
    assert "persistent-mount.service" in words("jit-disk-check.service", "Unit", "After")


@pytest.mark.parametrize("name", ["jit-router.service", "searcher-container.service", "ssh.service"])
def test_nothing_runs_before_the_firewall(name):
    assert "searcher-firewall.service" in words(name, "Unit", "Requires")
    assert "searcher-firewall.service" in words(name, "Unit", "After")


def test_the_router_starts_after_what_it_talks_to():
    after = words("jit-router.service", "Unit", "After")
    assert {"attestation-provider-server.service", "delay-pipe.service"} <= after
    # Without the provider the router still starts, and refuses builders itself.
    assert words("jit-router.service", "Unit", "Wants") == {"attestation-provider-server.service"}


def test_status_and_log_cap_wait_for_the_disk_check():
    # Only the order: the status also shows a refused disk.
    for name in "jit-router-watch.service", "jit-router-trim.service":
        assert "jit-disk-check.service" in words(name, "Unit", "After")
        assert words(name, "Unit", "Requires") == set()


def test_the_routers_sandbox():
    """Every line, so that a change here is always a decision."""
    service = dict(unit("jit-router.service")["Service"])
    assert service == {
        "User": "jit-router",
        "Group": "jit-router",
        "SupplementaryGroups": "attestation-provider jit-router-log",
        "UMask": "0027",
        "ExecStartPre": "+/usr/lib/jit-router/prepare",
        "EnvironmentFile": "-/run/jit-router/env",
        "ExecStart": "/run/jit-router/bin/jit-router",
        "StandardOutput": "append:/run/jit-router-log/bob.log",
        "StandardError": "append:/run/jit-router-log/bob.log",
        "Restart": "always",
        "RestartSec": "10",
        "TimeoutStartSec": "300",
        "CPUWeight": "1000",
        "CapabilityBoundingSet": "",
        "NoNewPrivileges": "yes",
        "ProtectSystem": "strict",
        "ReadWritePaths": "/run/jit-router-log",
        "InaccessiblePaths": "/persistent",
        "PrivateDevices": "yes",
        "PrivateTmp": "yes",
        "ProtectHome": "yes",
        "ProtectProc": "invisible",
        "ProtectKernelTunables": "yes",
        "ProtectKernelModules": "yes",
        "ProtectKernelLogs": "yes",
        "ProtectControlGroups": "yes",
        "RestrictAddressFamilies": "AF_INET AF_UNIX",
        "RestrictNamespaces": "yes",
        "LockPersonality": "yes",
        "MemoryDenyWriteExecute": "yes",
        "SystemCallFilter": "@system-service",
        "LimitCORE": "0",
    }


def test_the_delayed_log_has_no_way_out():
    service = unit("delay-pipe.service")["Service"]
    assert service["ExecStart"].endswith(
        "/usr/bin/delay-pipe /run/jit-router-log/bob.log /persistent/delayed_logs/output.log 300"
    )
    assert service["User"] == "delay-pipe"
    assert service["PrivateNetwork"] == "yes"
    assert service["ReadWritePaths"] == "/persistent/delayed_logs"
    assert service["LimitCORE"] == "0"
