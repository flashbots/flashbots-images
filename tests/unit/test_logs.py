import os
import pwd
import re
import shlex
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_prepare import PREPARE, box, environment  # noqa: F401
from test_watch import FLASHBOX, JIT, unit

TRIM = JIT / "mkosi.extra/usr/lib/jit-router/trim-log"
KIB = 1024
MAX = 64 * KIB
DELAY = 3


def as_user(user, *groups):
    groups = ["--groups", ",".join(groups)] if groups else ["--clear-groups"]
    return ["setpriv", f"--reuid={user}", f"--regid={user}", *groups, "--"]


@pytest.fixture
def logs():
    """The raw log on a memory file system, as in the image, with the image's owners and modes."""
    root = Path(tempfile.mkdtemp(dir="/dev/shm"))
    root.chmod(0o755)
    b = SimpleNamespace(root=root, pipe=None)
    b.raw_dir = root / "raw"
    b.raw = b.raw_dir / "bob.log"
    b.out = root / "delayed/output.log"
    for command in run_directories(b.raw_dir):
        subprocess.run(command, check=True)
    b.out.parent.mkdir()
    shutil.chown(b.out.parent, "delay-pipe", "delay-pipe")
    b.writers = []
    b.stubs = Path(tempfile.mkdtemp())  # /dev/shm doesn't allow programs
    yield b
    for process in [*b.writers, b.pipe]:
        if process:
            process.kill()
            process.wait()
    shutil.rmtree(root)
    shutil.rmtree(b.stubs)


def run_directories(log_dir):
    """The commands of the disk check's unit that create the raw log, for another directory."""
    commands = unit("jit-disk-check.service")["Service"]["ExecStartPre"].splitlines()
    commands = [c.replace("/run/jit-router-log", str(log_dir)) for c in commands]
    return [shlex.split(c) for c in commands if str(log_dir) in c]


def start_pipe(b, delay=DELAY):
    """delay-pipe as in the unit, but with another delay."""
    b.pipe = subprocess.Popen(
        [*as_user("delay-pipe", "jit-router-log"), "delay-pipe", b.raw, b.out, str(delay)],
        stderr=subprocess.DEVNULL,
    )
    wait_for(lambda: position(b) is not None)
    time.sleep(0.2)


def stop_pipe(b):
    b.pipe.kill()
    b.pipe.wait()


def position(b):
    """How far delay-pipe has read."""
    try:
        for fd in Path(f"/proc/{b.pipe.pid}/fd").iterdir():
            if os.readlink(fd) == str(b.raw):
                info = Path(f"/proc/{b.pipe.pid}/fdinfo/{fd.name}").read_text()
                return int(info.split()[1])
    except FileNotFoundError:
        pass
    return None


def wait_for(condition, timeout=20):
    end = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.02)


def write(b, *lines):
    """Appends as the router does: its own user, one open file in append mode."""
    script = 'exec >>"$0"; for line; do printf "%s\\n" "$line"; done'
    subprocess.run([*as_user("jit-router", "jit-router-log"), "bash", "-c", script, b.raw, *lines], check=True)


def output(b):
    return b.out.read_text() if b.out.exists() else ""


def memory(b):
    return b.raw.stat().st_blocks * 512


def trim(b, pid=None, limit=MAX):
    pid = pid if pid is not None else (b.pipe.pid if b.pipe else 0)
    (b.stubs / "systemctl").write_text(
        f'#!/bin/bash\n[[ "$*" == "show -P MainPID delay-pipe.service" ]] && echo {pid}\n'
    )
    (b.stubs / "systemctl").chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{b.stubs}:{os.environ['PATH']}",
        "LOG": str(b.raw),
        "MAX_BYTES": str(limit),
    }
    result = subprocess.run([TRIM], env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return result.stderr


# The delay


def test_raw_log_reaches_output_after_the_delay(logs):
    write(logs, "before the start")
    start_pipe(logs)
    began = time.monotonic()
    write(logs, "one", "two")
    while output(logs) == "":
        assert time.monotonic() - began < DELAY + 3
        time.sleep(0.02)
    assert time.monotonic() - began >= DELAY
    assert output(logs) == "one\ntwo\n"
    assert pwd.getpwuid(logs.out.stat().st_uid).pw_name == "delay-pipe"


def test_delay_pipe_restart_never_releases_early(logs):
    start_pipe(logs)
    write(logs, "waiting at the restart")
    time.sleep(1)
    stop_pipe(logs)
    write(logs, "while it is down")
    start_pipe(logs)
    began = time.monotonic()
    write(logs, "after")
    while output(logs) == "":
        assert time.monotonic() - began < DELAY + 3
        time.sleep(0.02)
    assert time.monotonic() - began >= DELAY
    time.sleep(1)
    assert output(logs) == "after\n"


# The cap


WRITER = """
import sys, time
with open(sys.argv[1], "ab", buffering=0) as log:
    for n in range(20000):
        log.write(b"%d %s\\n" % (n, b"x" * (n % 97)))
        if n % 5 == 0:
            time.sleep(0.001)
"""


def start_writer(b):
    b.writers.append(
        subprocess.Popen([*as_user("jit-router", "jit-router-log"), "python3", "-I", "-c", WRITER, b.raw])
    )
    return b.writers[-1]


def test_trim_loses_and_repeats_nothing(logs):
    start_pipe(logs)
    writer = start_writer(logs)
    trims, peak = 0, 0
    # Large for this writer: on a busy machine delay-pipe can be a second behind.
    limit = 256 * KIB
    while writer.poll() is None:
        # Paused while it is trimmed, so there are always lines it has not read.
        logs.pipe.send_signal(signal.SIGSTOP)
        time.sleep(0.02)
        before = memory(logs)
        assert trim(logs, limit=limit) == ""
        logs.pipe.send_signal(signal.SIGCONT)
        trims += memory(logs) < before
        time.sleep(0.05)
        peak = max(peak, before)
    assert writer.returncode == 0
    trim(logs, limit=limit)
    assert memory(logs) <= limit
    expected = "".join(f"{n} {'x' * (n % 97)}\n" for n in range(20000))
    end = time.monotonic() + DELAY + 5
    while len(output(logs)) < len(expected) and time.monotonic() < end:
        time.sleep(0.1)
    time.sleep(0.5)
    lines, count = output(logs).splitlines(), Counter(output(logs).splitlines())
    lost = [n for n, line in enumerate(expected.splitlines()) if count[line] == 0]
    print(f"{trims} trims while writing, at most {peak} bytes in memory of {len(expected)}")
    print(f"{len(lines)} lines out, {len(lost)} lost, {sum(n > 1 for n in count.values())} repeated")
    assert output(logs) == expected
    assert trims >= 2


def test_trim_leaves_a_small_log_alone(logs):
    start_pipe(logs)
    write(logs, "x" * 1000)
    before = logs.raw.read_bytes()
    trim(logs)
    assert logs.raw.read_bytes() == before


def test_trim_without_delay_pipe_keeps_the_cap(logs):
    write(logs, *["x" * 1000] * 200)
    trim(logs, pid=0)
    assert memory(logs) <= MAX
    start_pipe(logs, delay=1)
    write(logs, "after")
    wait_for(lambda: output(logs) != "")
    assert output(logs) == "after\n"


def test_stuck_delay_pipe_cannot_fill_the_memory(logs):
    """The lines it has not read are lost: the only case where trimming loses any."""
    start_pipe(logs, delay=1)
    # Longer than what follows the truncation: delay-pipe sees one only by the smaller size.
    read = "read" + "x" * 100
    write(logs, read)
    wait_for(lambda: position(logs) == logs.raw.stat().st_size)
    logs.pipe.send_signal(signal.SIGSTOP)
    write(logs, *["unread" + "x" * 1000] * 200)
    assert "delay-pipe" in trim(logs)
    assert memory(logs) <= MAX
    write(logs, "after")
    logs.pipe.send_signal(signal.SIGCONT)
    wait_for(lambda: "after" in output(logs))
    assert output(logs) == f"{read}\nafter\n"


# The router's own messages


def test_router_and_prepare_write_to_the_raw_log_only():
    service = unit("jit-router.service")["Service"]
    raw = unit("delay-pipe.service")["Service"]["ExecStart"].split()[1]
    assert service["StandardOutput"] == service["StandardError"] == f"append:{raw}"


def test_failing_prepare_is_seen_after_the_delay(logs, box):  # noqa: F811
    """With stdout and stderr as systemd opens them: by root, for appending."""
    start_pipe(logs)
    write(logs, "row 1")
    began = time.monotonic()
    before = logs.raw.stat()
    for _ in range(3):
        with open(logs.raw, "ab") as log:
            result = subprocess.run([PREPARE], env=environment(box), stdout=log, stderr=log)
        assert result.returncode == 10
    write(logs, "row 2")
    after = logs.raw.stat()
    assert (after.st_uid, after.st_gid, after.st_mode) == (
        before.st_uid, before.st_gid, before.st_mode,
    )
    wait_for(lambda: "row 2" in output(logs))
    assert time.monotonic() - began >= DELAY
    assert output(logs) == "row 1\n" + "prepare: jit-router is missing\n" * 3 + "row 2\n"


def test_open_output_goes_on_after_a_trim(logs):
    """The router's stdout stays open for its whole life, beside its own descriptor."""
    start_pipe(logs, delay=1)
    with open(logs.raw, "ab", buffering=0) as stdout:
        stdout.write(b"x" * 2 * MAX + b"\n")
        wait_for(lambda: position(logs) == logs.raw.stat().st_size)
        trim(logs)
        assert memory(logs) <= MAX
        stdout.write(b"after the hole\n")
        write(logs, "row")
        wait_for(lambda: position(logs) == logs.raw.stat().st_size)
        subprocess.run(["truncate", "-s", "0", logs.raw], check=True)
        stdout.write(b"after the truncation\n")
        assert logs.raw.read_bytes() == b"after the truncation\n"
    wait_for(lambda: "truncation" in output(logs))
    assert output(logs).splitlines()[1:] == ["after the hole", "row", "after the truncation"]


# The units


def test_raw_log_is_created_for_the_router_and_delay_pipe_only(logs):
    def look(path):
        s = path.stat()
        return stat.S_IMODE(s.st_mode), path.owner(), path.group()

    assert look(logs.raw_dir) == (0o750, "root", "jit-router-log")
    assert look(logs.raw) == (0o640, "jit-router", "jit-router-log")
    write(logs, "kept")
    for command in run_directories(logs.raw_dir):
        subprocess.run(command, check=True)
    assert logs.raw.read_text() == "kept\n"
    assert subprocess.run([*as_user("searcher"), "cat", logs.raw]).returncode != 0


def test_router_cannot_replace_the_raw_log(logs):
    """systemd opens the log as root and follows links, so the router must not place one."""
    for command in (["rm", "-f", logs.raw], ["mv", logs.raw, f"{logs.raw}.1"],
                    ["ln", "-s", "/etc/passwd", logs.raw_dir / "link"]):
        result = subprocess.run(
            [*as_user("jit-router", "jit-router-log"), *command], capture_output=True
        )
        assert result.returncode != 0
    assert [p.name for p in logs.raw_dir.iterdir()] == ["bob.log"]


def test_delay_pipe_reads_only_the_raw_log_and_is_unprivileged():
    service = unit("delay-pipe.service")["Service"]
    assert service["ExecStart"].split() == [
        "/usr/bin/delay-pipe",
        "/run/jit-router-log/bob.log",
        "/persistent/delayed_logs/output.log",
        "300",
    ]
    assert service["User"] == "delay-pipe"
    assert service["SupplementaryGroups"] == "jit-router-log"
    assert service["CapabilityBoundingSet"] == ""
    assert service["LimitCORE"] == "0"


def test_tests_use_the_image_version_of_delay_pipe():
    build = (FLASHBOX / "common/mkosi.build").read_text()
    version = re.search(r'"delay-pipe" \\\n\s+"(\S+)"', build)[1]
    dockerfile = (Path(__file__).parent / "Dockerfile").read_text()
    assert f"DELAY_PIPE_VERSION={version}\n" in dockerfile


def test_logrotate_rotates_as_delay_pipe():
    directory = Path("/persistent/delayed_logs")
    directory.mkdir(parents=True)
    try:
        shutil.chown(directory, "delay-pipe", "delay-pipe")
        log = directory / "output.log"
        log.write_text("line\n")
        shutil.chown(log, "delay-pipe", "delay-pipe")
        config = Path("/etc/jit-logrotate.conf")
        shutil.copyfile(JIT / "mkosi.extra/etc/logrotate.conf", config)
        subprocess.run(["logrotate", "--force", config], check=True)
        assert log.read_text() == ""
        rotated = directory / "output.log.1.gz"
        assert rotated.owner() == "delay-pipe"
    finally:
        shutil.rmtree("/persistent")


def test_logrotate_differs_from_common_only_in_the_user():
    common = (FLASHBOX / "common/mkosi.extra/etc/logrotate.conf").read_text().splitlines()
    own = (JIT / "mkosi.extra/etc/logrotate.conf").read_text().splitlines()
    assert [line for line in own if line.strip() != "su delay-pipe delay-pipe"] == common
    assert len(own) == len(common) + 1
