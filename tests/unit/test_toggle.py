"""A mode switch that is interrupted, with the image's own scripts and real rules."""

import fcntl
import os
import re
import signal
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_network import BOX, BUILDER, COMMON_BIN, STATE, STOPPED_AT, STRANGER, firewall, image
from test_network import init_container, ready, toggle, w, wait_for  # noqa: F401

SWITCHES = [("maintenance", "production"), ("production", "stopped"), ("stopped", "maintenance")]
JUMP = {"maintenance": "MAINTENANCE", "production": "PRODUCTION", "stopped": None}

# bash runs this before each command of a switch, but not before those of the
# checks that come first. It lists the commands, or kills the script at one.
POINTS = """
point() {
    case " ${FUNCNAME[*]} " in
        *check_*) return 0 ;;
        *move_to_production* | *disconnect_from_production* | *connect_to_maintenance*) ;;
        *) return 0 ;;
    esac
    printf '%s\\n' "${1//$'\\n'/ }" >>/tmp/stubs/points
    [ "$(wc -l </tmp/stubs/points)" != "$KILL_AT" ] || kill -KILL "$$" "$BASHPID"
    return 0
}
set -T
trap 'point "$BASH_COMMAND"' DEBUG
"""


def enter(w, mode):  # noqa: F811
    """Puts the box in a mode, with a connection from that mode or, when stopped, none."""
    if not hasattr(w, "saved"):
        w.saved = {}
        for name in "maintenance", "production", "stopped":
            if name != "maintenance":
                assert toggle(w).returncode == 0
            assert STATE.read_text() == name + "\n"
            w.saved[name] = w.box("iptables-save").stdout
    w.box("iptables-restore", input=w.saved[mode])
    w.box("conntrack", "-F")
    port, source = {"production": (50051, BUILDER)}.get(mode, (10022, STRANGER))
    if mode != "stopped":
        w.box("conntrack", "-I", "-p", "tcp", "-s", source, "-d", BOX, "--sport", 5555,
              "--dport", port, "--state", "ESTABLISHED", "--timeout", 1000)  # fmt: skip
    STATE.write_text(mode + "\n")
    STOPPED_AT.write_text("1000\n")
    (w.stubs / "points").unlink(missing_ok=True)


def look(w):  # noqa: F811
    """What is open now, whatever the state file says."""
    rules = w.box("iptables", "-S").stdout
    flows = w.box("conntrack", "-L").stdout
    return SimpleNamespace(
        state=STATE.read_text().strip(),
        into=re.findall(r"-A MODE_SELECTOR_IN -j (\w+)_IN", rules),
        out=re.findall(r"-A MODE_SELECTOR_OUT -j (\w+)_OUT", rules),
        builder="dport=50051" in flows,
        operator="dport=10022" in flows,
    )


def assert_whole(w, mode):  # noqa: F811
    now = look(w)
    jump = [JUMP[mode]] if JUMP[mode] else []
    assert (now.state, now.into, now.out) == (mode, jump, jump)
    if mode != "production":
        assert not now.builder
    if mode == "production":
        assert not now.operator


def killed_at(w, point):  # noqa: F811
    """Returns False if the switch ended before that point."""
    (w.stubs / "points.sh").write_text(POINTS)
    env = {**w.env, "BASH_ENV": str(w.stubs / "points.sh"), "KILL_AT": str(point)}
    result = w.box("bash", COMMON_BIN / "toggle", env=env, check=False)
    assert result.returncode in (0, -signal.SIGKILL), result.stdout + result.stderr
    return result.returncode != 0


@pytest.mark.parametrize("old,new", SWITCHES)
def test_a_killed_switch_is_safe_and_the_next_toggle_recovers(w, old, new):  # noqa: F811
    ready(w)
    point = 1
    while enter(w, old) or killed_at(w, point):
        where = f"{point}: {(w.stubs / 'points').read_text().splitlines()[-1]}"
        now = look(w)
        print(f"{old} -> {new}, killed before {where}: {vars(now)}")
        assert now.state in (old, new), where
        # The operator's edits count, and the box can reboot, only in maintenance.
        if now.builder or "PRODUCTION" in now.into + now.out:
            assert now.state == "production", where
        # The operator is never in the container together with a builder.
        if "PRODUCTION" in now.into:
            assert not now.operator and "MAINTENANCE" not in now.into + now.out, where
        # Maintenance only comes after a wait that began when all builders were cut.
        if now.state == "stopped" and old == "production":
            assert time.time() - int(STOPPED_AT.read_text()) < 60, where
            assert "Must wait" in toggle(w).stdout, where
            STOPPED_AT.write_text("1000\n")

        assert toggle(w).returncode == 0, where
        assert_whole(w, dict(SWITCHES)[now.state])
        point += 1
    assert_whole(w, new)
    assert point > 8


@pytest.mark.parametrize("old,new", SWITCHES)
def test_a_switch_finishes_when_the_session_ends(w, old, new):  # noqa: F811
    """Ctrl-C and a lost connection: signals to every process of the switch, and no reader."""
    ready(w)
    enter(w, old)
    process = subprocess.Popen(
        w.box.command("bash", COMMON_BIN / "toggle"), env=w.env, start_new_session=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
    )  # fmt: skip
    started = (b"Moving to", b"Disconnecting from", b"Connecting to")
    while not (line := process.stdout.readline()).startswith(started):
        assert line
    process.stdout.close()
    process.stderr.close()
    while process.poll() is None:
        for number in signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGPIPE:
            os.killpg(process.pid, number)
        time.sleep(0.002)
    assert process.returncode == 0
    assert_whole(w, new)


def test_a_toggle_that_waits_can_be_cancelled(w):  # noqa: F811
    """Otherwise it would switch later, when the operator no longer expects it."""
    ready(w)
    with open("/etc/searcher-network.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        process = subprocess.Popen(
            w.box.command("bash", COMMON_BIN / "toggle"), env=w.env, start_new_session=True
        )
        time.sleep(0.5)
        os.killpg(process.pid, signal.SIGINT)
        assert process.wait(timeout=5) != 0
    time.sleep(0.5)
    assert_whole(w, "maintenance")


def hang_podman(w):  # noqa: F811
    podman = Path("/usr/bin/podman")
    podman.write_text(f"#!/bin/sh\ntouch {w.stubs}/hangs\nsleep 120\n")


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_an_interrupt_during_the_checks_changes_nothing(w, number):  # noqa: F811
    ready(w)
    hang_podman(w)
    process = subprocess.Popen(
        w.box.command("bash", COMMON_BIN / "toggle"), env=w.env, start_new_session=True
    )
    wait_for(w.stubs / "hangs")
    os.killpg(process.pid, number)
    assert process.wait(timeout=30) != 0
    # The lock is free, also if a check that hangs is still there.
    with open("/etc/searcher-network.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    assert_whole(w, "maintenance")


def test_checks_that_hang_end_by_themselves(w):  # noqa: F811
    ready(w)
    hang_podman(w)
    started = time.monotonic()
    result = toggle(w)
    assert time.monotonic() - started < 30
    assert result.returncode != 0 and "not running" in result.stdout
    assert_whole(w, "maintenance")


def test_a_check_that_fails_changes_nothing(w):  # noqa: F811
    ready(w)
    w.container("iptables", "-F")
    assert toggle(w).returncode != 0
    assert_whole(w, "maintenance")


def test_l1_switches_say_and_do_the_same(w):  # noqa: F811
    image("flashbox-l1")
    firewall(w)
    assert init_container(w).returncode == 0
    for old, new in SWITCHES:
        STOPPED_AT.write_text("1000\n") if old == "stopped" else None
        result = toggle(w)
        assert result.returncode == 0
        assert result.stdout.startswith(f"Switching from {old} to {new}...\n")
        assert result.stdout.endswith("mode\nSuccessfully switched state\n")
        assert_whole(w, new)
    assert not STOPPED_AT.exists()
