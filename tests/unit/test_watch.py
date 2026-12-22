import configparser
import fcntl
import os
import shutil
import stat
import subprocess
import threading
import time
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from test_prepare import ROUTER, SECRET, SHA, STAT_FAILURES, box, environment  # noqa: F401
from test_prepare import operator_file, prepare, stub

FLASHBOX = Path(__file__).parents[2] / "modules/flashbox"
JIT = FLASHBOX / "flashbox-jit"
WATCH = JIT / "mkosi.extra/usr/lib/jit-router/watch"
UNITS = "etc/systemd/system"
KEYS = ["disk", "router", "code", "location", "paused", "sha256"]
RESTART = "restart --no-block jit-router.service"

# Values as systemd 257 prints them. Everything but `restart` reads files that the test sets.
SYSTEMCTL = """
if [[ $1 == show ]]; then
    cat "{dir}/$4.$3"
else
    echo "$*" >>"{dir}/calls"
fi
"""


def last_prepare(outcome):
    return (
        "{ path=/usr/lib/jit-router/prepare ; argv[]=/usr/lib/jit-router/prepare ; "
        "ignore_errors=no ; start_time=[Tue 2026-12-22 10:00:00 UTC] ; "
        f"stop_time=[Tue 2026-12-22 10:00:01 UTC] ; pid=123 ; {outcome} }}\n"
    )


class Systemd:
    """A systemctl that shows what the test sets and records what it is asked to do."""

    def __init__(self, box):
        self.dir = box.root / "systemd"
        self.dir.mkdir()
        self.env = stub(box, "systemctl", SYSTEMCTL.format(dir=self.dir))
        self.disk("active")
        self.router("active", "running", since=3600)
        self.prepared("code=exited ; status=0")

    def disk(self, state):
        (self.dir / "jit-disk-check.service.ActiveState").write_text(state + "\n")

    def router(self, state, sub="", since=0):
        """`since` is how many seconds ago it last became active."""
        (self.dir / "jit-router.service.ActiveState").write_text(state + "\n")
        (self.dir / "jit-router.service.SubState").write_text(sub + "\n")
        entered = int((time.monotonic() - since) * 1_000_000)
        (self.dir / "jit-router.service.ActiveEnterTimestampMonotonic").write_text(f"{entered}\n")

    def prepared(self, outcome):
        (self.dir / "jit-router.service.ExecStartPre").write_text(last_prepare(outcome))

    def calls(self):
        """What was asked since the last look."""
        path = self.dir / "calls"
        lines = path.read_text().splitlines() if path.exists() else []
        path.unlink(missing_ok=True)
        return lines


@pytest.fixture
def running(box):  # noqa: F811
    """A box in maintenance whose router started with location us and CURVE paused."""
    box.stored.write_bytes(ROUTER)
    box.paused = box.uploads / "paused"
    operator_file(box.paused, b"CURVE\n")
    result = prepare(box)
    assert result.returncode == 0, result.stderr
    box.status_dir = box.root / "status"
    box.status_dir.mkdir()
    box.runtime = box.root / "run/watch"
    box.systemd = Systemd(box)
    return box


def watch(box, **env):  # noqa: F811
    shutil.rmtree(box.runtime, ignore_errors=True)
    box.runtime.mkdir(mode=0o700)
    result = subprocess.run(
        [WATCH],
        env=environment(
            box,
            STATUS_DIR=str(box.status_dir),
            RUNTIME_DIRECTORY=str(box.runtime),
            **{**box.systemd.env, **env},
        ),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout + result.stderr == ""
    assert [p.name for p in box.status_dir.iterdir()] == ["status"]
    lines = (box.status_dir / "status").read_text().splitlines()
    assert [line.split("=")[0] for line in lines] == KEYS
    return dict(line.split("=", 1) for line in lines)


def set_mode(box, mode):  # noqa: F811
    box.state.write_text(mode + "\n")


# Changes


def test_unchanged_settings_do_not_restart(running):
    status = watch(running)
    assert running.systemd.calls() == []
    assert status["code"] == "0"
    # The same values, written differently.
    operator_file(running.paused, b"\r\nCURVE\r\n\r\n")
    operator_file(running.uploads / "location", b"us")
    watch(running)
    assert running.systemd.calls() == []


@pytest.mark.parametrize(
    "name,content",
    [("paused", b"CURVE\nBAL_STABLE\n"), ("paused", b""), ("paused", None), ("location", b"eu\n")],
)
def test_change_in_maintenance_restarts(running, name, content):
    if content is None:
        (running.uploads / name).unlink()
    else:
        operator_file(running.uploads / name, content)
    watch(running)
    assert running.systemd.calls() == [RESTART]
    assert prepare(running).returncode == 0
    watch(running)
    assert running.systemd.calls() == []


@pytest.mark.parametrize("mode", ["production", "stopped", ""])
def test_change_in_production_does_nothing(running, mode):
    set_mode(running, mode)
    operator_file(running.paused, b"BAL_STABLE\n")
    operator_file(running.uploads / "location", b"eu\n")
    status = watch(running)
    assert running.systemd.calls() == []
    assert (status["location"], status["paused"]) == ("us", "CURVE")


def test_missing_state_file_is_not_maintenance(running):
    running.state.unlink()
    operator_file(running.paused, b"BAL_STABLE\n")
    watch(running)
    assert running.systemd.calls() == []


def test_change_made_in_production_applies_in_maintenance(running):
    set_mode(running, "production")
    operator_file(running.paused, b"BAL_STABLE\n")
    watch(running)
    assert prepare(running).returncode == 0  # a crash in production
    assert watch(running)["paused"] == "CURVE"
    set_mode(running, "stopped")
    watch(running)
    assert running.systemd.calls() == []
    set_mode(running, "maintenance")
    watch(running)
    assert running.systemd.calls() == [RESTART]
    assert prepare(running).returncode == 0
    assert watch(running)["paused"] == "BAL_STABLE"
    assert running.systemd.calls() == []


def test_production_before_the_restart_keeps_the_old_values(running):
    operator_file(running.paused, b"BAL_STABLE\n")
    watch(running)
    assert running.systemd.calls() == [RESTART]
    set_mode(running, "production")
    assert prepare(running).returncode == 0
    assert watch(running)["paused"] == "CURVE"
    assert running.systemd.calls() == []


def test_mode_is_read_after_a_running_switch_ends(running):
    operator_file(running.paused, b"BAL_STABLE\n")
    with open(running.lock, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)

        def switch():
            time.sleep(1)
            set_mode(running, "production")
            fcntl.flock(lock, fcntl.LOCK_UN)

        thread = threading.Thread(target=switch)
        thread.start()
        watch(running)
        thread.join()
    assert running.systemd.calls() == []


def test_busy_mode_switch_changes_nothing_but_the_status_is_written(running):
    operator_file(running.paused, b"BAL_STABLE\n")
    with open(running.lock, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        status = watch(running)
    assert running.systemd.calls() == []
    assert status["paused"] == "CURVE"


def test_lock_is_free_during_the_restart(running):
    operator_file(running.paused, b"BAL_STABLE\n")
    log = running.root / "lock-at-restart"
    probe = f"[[ $1 != restart ]] || flock -n {running.lock} echo free >{log}\n"
    env = stub(running, "systemctl", probe + SYSTEMCTL.format(dir=running.systemd.dir))
    watch(running, **env)
    assert log.read_text() == "free\n"


@pytest.mark.parametrize("state", ["activating", "deactivating", "inactive", "failed"])
def test_router_that_is_not_running_is_left_to_systemd(running, state):
    """Its next start reads the settings anyway. A restart every 10 s would never let it finish."""
    running.systemd.router(state)
    operator_file(running.paused, b"BAL_STABLE\n")
    assert watch(running)["router"] == "stopped"
    assert running.systemd.calls() == []


@pytest.mark.parametrize("disk", ["failed", "activating"])
def test_unchecked_disk_is_not_read(running, disk):
    running.systemd.disk(disk)
    operator_file(running.paused, b"BAL_STABLE\n")
    status = watch(running)
    assert running.systemd.calls() == []
    assert status["disk"] == {"failed": "refused", "activating": "waiting"}[disk]


# Invalid changes


@pytest.mark.parametrize(
    "name,content,code", [("paused", b"CURVE\nnot valid\n", "13"), ("location", b"mars\n", "12")]
)
def test_invalid_edit_shows_its_code_and_never_restarts(running, name, content, code):
    operator_file(running.uploads / name, content)
    for _ in range(3):
        status = watch(running)
        assert status["code"] == code
        assert (status["location"], status["paused"]) == ("us", "CURVE")
        assert running.systemd.calls() == []
    # Corrected: applied once.
    operator_file(running.uploads / "location", b"us\n")
    operator_file(running.paused, b"CURVE\nBAL_STABLE\n")
    watch(running)
    assert running.systemd.calls() == [RESTART]
    prepare(running)
    assert watch(running)["code"] == "0"
    assert running.systemd.calls() == []


@pytest.mark.parametrize("failure", STAT_FAILURES)
def test_failed_check_of_paused_does_not_unpause(running, failure):
    env = stub(
        running,
        "stat",
        f'[[ ${{*: -1}} == */paused ]] && {{ {STAT_FAILURES[failure]}; }}\nexec "$REAL" "$@"',
    )
    assert watch(running, **env)["code"] == "13"
    assert running.systemd.calls() == []


# The status


@pytest.mark.parametrize("kind", ["text", "link", "fifo"])
def test_status_shows_code_and_active_values_only(running, kind):
    secret = running.root / "secret"
    secret.write_text(SECRET + "\n")
    secret.chmod(0o600)
    if kind == "text":
        operator_file(running.paused, f"BAL_STABLE\ncode=0 {SECRET}\n".encode())
    else:
        running.paused.unlink()
        running.paused.symlink_to(secret) if kind == "link" else os.mkfifo(running.paused)
    watch(running)
    assert (running.status_dir / "status").read_text() == (
        f"disk=ok\nrouter=not-ready\ncode=13\nlocation=us\npaused=CURVE\nsha256={SHA}\n"
    )


def test_status_before_the_first_start(running):
    shutil.rmtree(running.run_dir / "accepted")
    set_mode(running, "production")
    running.systemd.router("activating")
    running.systemd.prepared("code=exited ; status=14")
    assert watch(running) == {
        "disk": "ok", "router": "stopped", "code": "14",
        "location": "", "paused": "", "sha256": SHA,
    }


def test_status_shows_how_the_last_prepare_ended(running):
    running.systemd.router("activating")
    running.systemd.prepared("code=exited ; status=10")
    assert watch(running)["code"] == "10"
    # Running now, so it has no result yet: the last one stays.
    running.systemd.prepared("code=(null) ; status=0/0")
    assert watch(running)["code"] == "10"
    running.systemd.prepared("code=killed ; status=15/TERM")
    assert watch(running)["code"] == "1"
    running.systemd.prepared("code=exited ; status=0")
    assert watch(running)["code"] == "0"


def test_status_shows_a_router_that_keeps_exiting(running):
    """The states are the ones systemd 257 goes through, 10 s apart from each other."""
    running.systemd.router("activating", "auto-restart", since=11)
    status = watch(running)
    assert (status["router"], status["code"], status["paused"]) == ("stopped", "15", "CURVE")
    # It starts again, which proves nothing yet.
    running.systemd.router("activating", "start-pre")
    running.systemd.prepared("code=(null) ; status=0/0")
    assert watch(running)["code"] == "15"
    running.systemd.router("active", "running", since=1)
    running.systemd.prepared("code=exited ; status=0")
    status = watch(running)
    assert (status["router"], status["code"]) == ("not-ready", "15")
    running.systemd.router("activating", "auto-restart-queued")
    assert watch(running)["code"] == "15"
    # It runs, and only waits for reth.
    running.systemd.router("active", "running", since=40)
    status = watch(running)
    assert (status["router"], status["code"]) == ("not-ready", "0")


def test_router_that_answers_no_longer_keeps_exiting(running, readyz):
    running.systemd.router("activating", "auto-restart")
    assert watch(running)["code"] == "15"
    running.systemd.router("active", "running", since=1)
    status = watch(running)
    assert (status["router"], status["code"]) == ("ready", "0")


def test_first_start_is_not_an_exit(running):
    running.systemd.router("active", "running", since=1)
    assert watch(running)["code"] == "0"
    running.systemd.router("deactivating", "stop-sigterm")
    assert watch(running)["code"] == "0"


def test_problems_of_prepare_come_before_an_exit(running):
    running.systemd.router("activating", "auto-restart")
    running.systemd.prepared("code=exited ; status=11")
    assert watch(running)["code"] == "11"
    running.systemd.prepared("code=exited ; status=0")
    operator_file(running.paused, b"not valid\n")
    assert watch(running)["code"] == "13"


def test_status_is_replaced_whole_and_readable_in_the_container(running):
    watch(running)
    path = running.status_dir / "status"
    before = path.stat()
    assert stat.S_IMODE(before.st_mode) == 0o644
    with open(path) as old:
        content = old.read()
        running.systemd.router("failed")
        watch(running)
        old.seek(0)
        assert old.read() == content
    assert path.stat().st_ino != before.st_ino


@pytest.fixture
def readyz():
    answer = {"code": 200, "paths": []}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            answer["paths"].append(self.path)
            self.send_response(answer["code"])
            self.end_headers()
            self.wfile.write(b"secret=1\n")

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 8081), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield answer
    server.shutdown()
    server.server_close()


def test_status_ready_follows_readyz(running, readyz):
    assert watch(running)["router"] == "ready"
    readyz["code"] = 503
    assert watch(running)["router"] == "not-ready"
    readyz["code"] = 200
    assert watch(running)["router"] == "ready"
    assert set(readyz["paths"]) == {"/readyz"}
    # Something else may hold the port while the router is down.
    running.systemd.router("activating")
    assert watch(running)["router"] == "stopped"


# The units


class Unit(configparser.ConfigParser):
    """A unit with its drop-ins. Repeated keys add up and an empty value resets, as in systemd."""

    class Values(OrderedDict):
        def __setitem__(self, key, value):
            if isinstance(value, list) and key in self and isinstance(self[key], list):
                value = [] if value == [""] else self[key] + value
            super().__setitem__(key, value)

    def __init__(self, *paths):
        super().__init__(dict_type=self.Values, strict=False, interpolation=None)
        self.optionxform = str
        # In one go: across several reads, configparser would replace the values.
        self.read_string("\n".join(path.read_text() for path in paths))


def unit(name):
    """As in the image: a later module's file replaces an earlier one's, and drop-ins add up."""
    modules = ["common", "flashbox-l1", "flashbox-jit"]
    folders = [FLASHBOX / module / "mkosi.extra" / UNITS for module in modules]
    files = [folder / name for folder in folders if (folder / name).exists()][-1:]
    drop_ins = {p.name: p for folder in folders for p in (folder / f"{name}.d").glob("*.conf")}
    return Unit(*files, *(drop_ins[key] for key in sorted(drop_ins)))


def test_router_keeps_accepted_settings_across_restarts():
    service = unit("jit-router.service")["Service"]
    # systemd would delete /run/jit-router whenever the router stops.
    assert "RuntimeDirectory" not in service
    assert service["Restart"] == "always"
    assert unit("jit-router.service")["Unit"]["StartLimitIntervalSec"] == "0"
    assert int(service["TimeoutStartSec"]) == 300


def test_image_starts_the_units():
    postinst = (JIT / "mkosi.postinst").read_text()
    for name in ["jit-router.service", "jit-router-watch.timer", "jit-router-trim.timer"]:
        assert name in postinst


def test_units_are_valid():
    """In place, so that the drop-ins and the scripts they name are found."""
    for tree in (FLASHBOX / "common/mkosi.extra", JIT / "mkosi.extra"):
        for part in (UNITS, "usr/lib/jit-router", "usr/bin"):
            if (tree / part).exists():
                shutil.copytree(tree / part, Path("/") / part, dirs_exist_ok=True)
    minimal = FLASHBOX.parents[1] / "shared/mkosi.extra" / UNITS / "minimal.target"
    shutil.copy(minimal, Path("/") / UNITS)
    # Not in this container: the router comes from prepare, the others from packages.
    for name in ["/run/jit-router/bin/jit-router", "/usr/bin/flashbox-attestation-provider"]:
        if not Path(name).exists():
            Path(name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy("/bin/true", name)
    try:
        units = [
            "jit-disk-check.service", "jit-router.service", "delay-pipe.service",
            "jit-router-watch.service", "jit-router-watch.timer",
            "jit-router-trim.service", "jit-router-trim.timer",
        ]
        result = subprocess.run(
            ["systemd-analyze", "verify", "--man=no", "--recursive-errors=no", *units],
            capture_output=True, text=True,
        )
    finally:
        shutil.rmtree("/run/jit-router")
    assert (result.returncode, result.stdout + result.stderr) == (0, "")
