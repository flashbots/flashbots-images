"""The container, the firewall and the mode switch, with the image's own scripts.

Real iptables and conntrack run in network namespaces and real packets are sent:
- box: the host. Podman's network helper (pasta) runs there as user searcher and
  opens the container's connections, so that user stands for the container.
- net: the internet, with a builder, a stranger and BuilderNet's feed.
- container: the container's namespace, with its own rules.

The tests of what the container can reach run the real pasta between the two.
"""

import json
import os
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_check_config import write_valid

REPO = Path(__file__).resolve().parents[2]
FLASHBOX = REPO / "modules/flashbox"
JIT = FLASHBOX / "flashbox-jit"
COMMON_BIN = FLASHBOX / "common/mkosi.extra/usr/bin"
DATA = Path(__file__).parent / "data"

BOX = "203.0.113.10"
BUILDER = "152.233.83.103"  # in BUILDER_ALLOWLIST, and a pamm-stream feed
STRANGER = "198.51.100.7"
CONTAINER = "192.0.2.2"
METRICS = "10.88.0.100"
ROUTE, HTTP, ATTESTED, RETH, FEED = 50051, 8081, 8745, 8545, 8645

STATE = Path("/etc/searcher-network.state")
STOPPED_AT = Path("/etc/searcher-network-last-stop.timestamp")
KEY = "ssh-mldsa44-ed25519 AAAAE3NzaC1tbGRzYTQ0LWVkMjU1MTkAAAVA" + "k" * 1792

# Every connection gets back what it sends.
SERVER = """
import selectors, socket, sys
s = selectors.DefaultSelector()
for listen in sys.argv[1:]:
    host, port = listen.split(":")
    l = socket.create_server((host, int(port)), backlog=512)
    s.register(l, selectors.EVENT_READ, True)
print("up", flush=True)
while True:
    for key, _ in s.select():
        if key.data:
            s.register(key.fileobj.accept()[0], selectors.EVENT_READ, False)
            continue
        try:
            data = key.fileobj.recv(4096)
        except OSError:
            data = b""
        if data:
            key.fileobj.sendall(data)
        else:
            s.unregister(key.fileobj)
            key.fileobj.close()
"""

CONNECT = """
import selectors, socket, sys, time
host, port, source, count = sys.argv[1], int(sys.argv[2]), sys.argv[3], int(sys.argv[4])
sel, results = selectors.DefaultSelector(), {}
for i in range(count):
    c = socket.socket()
    c.setblocking(False)
    if source:
        sources = source.split(",")
        c.bind((sources[i % len(sources)], 0))
    c.connect_ex((host, port))
    results[i] = "timeout"
    sel.register(c, selectors.EVENT_WRITE, i)
end = time.monotonic() + 0.8
while sel.get_map() and (left := end - time.monotonic()) > 0:
    for key, _ in sel.select(left):
        error = key.fileobj.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
        results[key.data] = {0: "open", 111: "refused"}.get(error, str(error))
        sel.unregister(key.fileobj)
print(*results.values())
"""

# The local ports of three connections, kept open, that may only use 50050 to 50052.
LOCAL_PORTS = """
import socket, struct
IP_LOCAL_PORT_RANGE = 51
server = socket.create_server(("127.0.0.1", 0))
ports, open_ = [], []
for _ in range(3):
    c = socket.socket()
    c.setsockopt(socket.IPPROTO_IP, IP_LOCAL_PORT_RANGE, struct.pack("=I", 50050 | 50052 << 16))
    open_.append(c)
    try:
        c.connect(server.getsockname())
        ports.append(c.getsockname()[1])
    except OSError as e:
        ports.append(e.strerror)
if 50051 not in ports:
    socket.create_server(("0.0.0.0", 50051))
print(*sorted(map(str, ports)), sep=",")
"""

# One line in, "echo" or "silence" out, over one connection.
STREAM = """
import socket, sys
c = socket.create_connection((sys.argv[1], int(sys.argv[2])), 2, (sys.argv[3], int(sys.argv[4])))
c.settimeout(1.5)
print("up", flush=True)
for line in sys.stdin:
    try:
        c.sendall(line.encode())
        print("echo" if c.recv(4096) else "closed", flush=True)
    except OSError:
        print("silence", flush=True)
"""

# Both ends run this. Each uses every port in PORTS as its own and as the other
# end's, over UDP and TCP, and both calls and listens. It also calls from a port
# that the other end never calls, so that calls don't always cross. A line on stdin
# prints what has arrived since the last one, as "protocol caller>called".
PROBE = """
import json, resource, selectors, socket, sys, time
hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))
mine, theirs, ports, extra = (json.loads(a) for a in sys.argv[1:])
s, got, udp, calls, streams = selectors.DefaultSelector(), set(), [], [], []

def new(kind, address):
    c = socket.socket(socket.AF_INET, kind)
    c.setblocking(False)
    c.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    c.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    c.bind(address)
    return c

def call():
    while calls:
        c = calls.pop()[0]
        s.unregister(c)
        c.close()
    for own in ((a, p) for a in mine for p in ports + [extra]):
        for other in ((a, p) for a in theirs for p in ports):
            c = new(socket.SOCK_STREAM, own)
            c.connect_ex(other)
            calls.append((c, f"tcp {own[1]}>{other[1]}"))
            s.register(c, selectors.EVENT_WRITE, "call")

for own in ((a, p) for a in mine for p in ports + [extra]):
    udp.append((new(socket.SOCK_DGRAM, own), own[1]))
    s.register(udp[-1][0], selectors.EVENT_READ, "data")
    listener = new(socket.SOCK_STREAM, own)
    listener.listen(512)
    s.register(listener, selectors.EVENT_READ, "listener")
s.register(sys.stdin, selectors.EVENT_READ, "ask")
call()
print("up", flush=True)
tick = 0
while True:
    if time.monotonic() > tick:
        tick = time.monotonic() + 0.3
        for c, own in udp:
            for other in ((a, p) for a in theirs for p in ports):
                try:
                    c.sendto(f"udp {own}>{other[1]} ".encode(), other)
                except OSError:
                    pass
        for c, tag in streams:
            try:
                c.send(tag.encode() + b" ")
            except OSError:
                pass
    for key, _ in s.select(0.1):
        c = key.fileobj
        if key.data == "ask":
            if not c.readline():
                sys.exit()
            print(json.dumps(sorted(got)), flush=True)
            got.clear()
            call()
            break
        if key.data == "listener":
            try:
                s.register(c.accept()[0], selectors.EVENT_READ, "data")
            except OSError:
                pass
        elif key.data == "call":
            (entry,) = [e for e in calls if e[0] is c]
            calls.remove(entry)
            s.unregister(c)
            if c.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) == 0:
                streams.append(entry)
                s.register(c, selectors.EVENT_READ, "data")
            else:
                c.close()
        else:
            try:
                data = c.recv(4096)
            except OSError:
                data = b""
            words = data.decode().split()
            got.update(map(" ".join, zip(words[::2], words[1::2])))
            if not data and c.type == socket.SOCK_STREAM:
                s.unregister(c)
                c.close()
"""

# The operator's SSH session on the host: root accepts, then becomes searcher.
SESSION = """
import os, socket
l = socket.create_server(("0.0.0.0", 22))
print("up", flush=True)
c = l.accept()[0]
os.setgid(1000)
os.setuid(1000)
while data := c.recv(4096):
    c.sendall(data)
"""

# Runs the command as root and records it. The scripts only become searcher here.
SU = """#!/bin/sh
for command; do :; done
python3 -c 'import json,sys; print(json.dumps(sys.argv[1]))' "$command" >> /tmp/stubs/su.log
HOME=/tmp exec /bin/sh -c "$command"
"""

PODMAN = """#!/usr/bin/env python3
import json, pathlib, subprocess, sys
stubs, args = pathlib.Path("/tmp/stubs"), sys.argv[1:]
pid = (stubs / "pid").read_text()
rules = subprocess.run(["/usr/bin/nsenter", "--target", pid, "--net", "iptables", "-S", "OUTPUT"],
                       capture_output=True, text=True).stdout
with open(stubs / "podman.log", "a") as log:
    print(json.dumps({"args": args, "rules": rules}), file=log)
if args[0] == "inspect":
    print("running" if "Status" in args[2] else pid)
elif args[0] == "exec" and args[1] == "-d":
    if (stubs / "exec-fails").exists():
        sys.exit(125)
    subprocess.Popen(args[3:], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
"""

NSENTER = """#!/bin/sh
printf '%s\\n' "$*" >> /tmp/stubs/nsenter.log
exec /usr/bin/nsenter "$@"
"""


def run(*command, **options):
    check = options.pop("check", True)
    result = subprocess.run([str(c) for c in command], capture_output=True, text=True, **options)
    assert not check or result.returncode == 0, f"{command}: {result.stdout}{result.stderr}"
    return result


# The container's user namespace belongs to searcher, as rootless podman makes it.
# The capability is only for the kernels that restrict who may make one.
ROOTLESS = [
    "setpriv", "--reuid=searcher", "--regid=searcher", "--clear-groups",
    "--inh-caps=+sys_admin", "--ambient-caps=+sys_admin",
    "unshare", "--user", "--map-root-user", "--net",
]  # fmt: skip

# As podman starts it, with the ports of searcher-container-before-init.
PASTA = [
    "pasta", "--config-net", "--quiet", "--foreground", "--no-map-gw",
    "--map-guest-addr", "169.254.1.2", "-T", "none", "-U", "none",
    "-t", "10022:22", "-t", "8551:8551", "-t", "30303:30303", "-t", "127.0.0.1/8545:8545",
    "-u", "30303:30303",
]  # fmt: skip


class Namespace:
    def __init__(self, *unshare):
        self.holder = subprocess.Popen([*(unshare or ["unshare", "--net"]), "sleep", "infinity"])
        own = os.readlink("/proc/self/ns/net")
        while os.readlink(f"/proc/{self.holder.pid}/ns/net") == own:
            time.sleep(0.01)
        self.processes = [self.holder]
        self("ip", "link", "set", "lo", "up")

    @property
    def pid(self):
        return self.holder.pid

    def command(self, *command, user=None):
        user = ["setpriv", f"--reuid={user}", f"--regid={user}", "--clear-groups"] if user else []
        enter = ["/usr/bin/nsenter", "--target", str(self.pid), "--net"]
        return [*enter, *user, *(str(c) for c in command)]

    def __call__(self, *command, user=None, **options):
        return run(*self.command(*command, user=user), **options)

    def start(self, *command, **options):
        process = subprocess.Popen(
            self.command(*command), text=True, stdout=subprocess.PIPE, **options
        )
        self.processes.append(process)
        assert process.stdout.readline() == "up\n"
        return process

    def serve(self, *listen):
        self.start("python3", "-c", SERVER, *listen)

    def connect(self, host, port, user=None, source="", count=1):
        out = self("python3", "-c", CONNECT, host, port, source, count, user=user).stdout.split()
        return out[0] if count == 1 else out

    def stream(self, host, port, source, source_port=0):
        process = self.start(
            "python3", "-c", STREAM, host, port, source, source_port, stdin=subprocess.PIPE
        )

        def ask():
            process.stdin.write("x\n")
            process.stdin.flush()
            return process.stdout.readline().strip()

        return ask

    def close(self):
        for process in reversed(self.processes):
            process.kill()
            process.wait()


def link(a, a_name, a_ips, b, b_name, b_ips):
    a("ip", "link", "add", a_name, "type", "veth", "peer", "name", b_name, "netns", b.pid)
    for ns, name, ips in (a, a_name, a_ips), (b, b_name, b_ips):
        for ip in ips:
            ns("ip", "addr", "add", f"{ip}/32", "dev", name)
        ns("ip", "link", "set", name, "up")


def image(name):
    """The image's files in /etc/bob: flashbox-jit's replace flashbox-l1's."""
    shutil.rmtree("/etc/bob", ignore_errors=True)
    for module in ["flashbox-l1", "flashbox-jit"][: 1 + (name == "flashbox-jit")]:
        shutil.copytree(FLASHBOX / module / "mkosi.extra/etc/bob", "/etc/bob", dirs_exist_ok=True)


def stub(path, text):
    path = Path(path)
    path.write_text(text)
    path.chmod(0o755)


@pytest.fixture
def w():
    """Box, internet and container, before the image's scripts have run."""
    w = SimpleNamespace(box=Namespace(), net=Namespace(), container=Namespace())
    link(w.container, "eth0", [CONTAINER], w.net, "container", [])
    w.container("ip", "route", "add", "default", "dev", "eth0")
    w.net("ip", "route", "add", CONTAINER, "dev", "container")
    yield from world(w)


@pytest.fixture
def p():
    """The same, but the container's only way out is pasta, on the box."""
    container = Namespace(*ROOTLESS)
    yield from world(SimpleNamespace(box=Namespace(), net=Namespace(), container=container))


def start_pasta(w):
    command = w.box.command(*PASTA, w.container.pid, user="searcher")
    w.box.processes.append(subprocess.Popen(command))
    deadline = time.monotonic() + 10
    while BOX not in w.container("ip", "-4", "addr").stdout:
        assert time.monotonic() < deadline, "pasta did not start"
        time.sleep(0.05)


def world(w):
    link(w.box, "eth0", [BOX], w.net, "box", [BUILDER, STRANGER, METRICS])
    w.box("ip", "route", "add", "default", "dev", "eth0")
    w.net("ip", "route", "add", BOX, "dev", "box")

    w.stubs = Path("/tmp/stubs")
    w.stubs.mkdir()
    (w.stubs / "bin").mkdir()
    (w.stubs / "pid").write_text(str(w.container.pid))
    stub(w.stubs / "bin/su", SU)
    stub(w.stubs / "bin/nsenter", NSENTER)
    stub("/usr/bin/podman", PODMAN)
    w.env = {**os.environ, "PATH": f"{w.stubs}/bin:{os.environ['PATH']}"}

    hostkey = Path("/etc/searcher/ssh_hostkey/host_key")
    hostkey.parent.mkdir(parents=True, exist_ok=True)
    hostkey.touch()
    Path("/etc/searcher_key").write_text(KEY)
    Path("/persistent").mkdir(exist_ok=True)
    yield w
    for ns in w.box, w.net, w.container:
        ns.close()
    shutil.rmtree(w.stubs)
    shutil.rmtree("/persistent")
    for path in STATE, STOPPED_AT:
        path.unlink(missing_ok=True)


def firewall(w):
    w.box("sh", COMMON_BIN / "init-firewall.sh")


def init_container(w):
    started = time.monotonic()
    result = run("sh", COMMON_BIN / "init-container.sh", env=w.env, check=False)
    w.took = time.monotonic() - started
    return result


def toggle(w):
    return w.box("bash", COMMON_BIN / "toggle", env=w.env, check=False)


def to_production(w):
    result = toggle(w)
    assert result.returncode == 0, result.stdout + result.stderr
    assert STATE.read_text() == "production\n"


def podman_calls(w, *start):
    calls = [json.loads(line) for line in (w.stubs / "podman.log").read_text().splitlines()]
    return [c for c in calls if c["args"][: len(start)] == list(start)]


def podman_run_text(w):
    """The command line as the script hands it to the shell, with a short key."""
    commands = [json.loads(line) for line in (w.stubs / "su.log").read_text().splitlines()]
    (command,) = [c for c in commands if "podman run" in c]
    return command.replace(KEY, "SEARCHER_KEY")


def ready(w):
    """The flashbox-jit image, in maintenance."""
    image("flashbox-jit")
    firewall(w)
    result = init_container(w)
    assert result.returncode == 0, result.stdout + result.stderr


# The container


def test_l1_podman_command_is_unchanged(w):
    # The file was written by the script as it was before the optional variables.
    image("flashbox-l1")
    assert init_container(w).returncode == 0
    assert podman_run_text(w) == (DATA / "flashbox-l1-podman-run.txt").read_text()


def test_jit_podman_command(w):
    ready(w)
    ((args),) = [c["args"] for c in podman_calls(w, "run")]
    options = args[: args.index("docker.io/library/ubuntu:24.04")]
    values = {o: [] for o in ("-p", "-v", "--name")}
    flags, rest = [], iter(options[1:])
    for option in rest:
        values[option].append(next(rest)) if option in values else flags.append(option)
    # Nothing else: no capability, no privilege, no other network or device.
    assert flags == ["-d", "--replace", "--init"]
    assert sorted(values["-p"]) == [
        "10022:22", "127.0.0.1:8545:8545", "30303:30303", "30303:30303/udp", "8551:8551",
    ]  # fmt: skip
    assert sorted(values["-v"]) == [
        "/etc/searcher-logrotate.conf:/tmp/searcher.conf:ro",
        "/etc/searcher/ssh_hostkey:/etc/searcher/ssh_hostkey:ro",
        "/opt/flashbox-ssh:/opt/flashbox-ssh:ro",
        "/persistent/lighthouse_logs:/var/log/lighthouse:ro",
        "/persistent/searcher:/persistent:rw",
        "/persistent/searcher_logs:/var/log/searcher:rw",
        "/run/jit-router-status:/run/jit-router-status:ro",
        "/tmp/jwt.hex:/secrets/jwt.hex:ro",
    ]


def test_podman_defaults_give_no_capability():
    conf = (FLASHBOX / "common/mkosi.extra/etc/containers/containers.conf").read_text()
    for setting in "default_capabilities", "privileged", "netns", "volumes", "pasta_options":
        assert setting not in conf


def test_container_cannot_reach_8645(w):
    w.net.serve(f"{BUILDER}:{FEED}", f"{BUILDER}:443")
    assert w.container.connect(BUILDER, FEED) == "open"
    ready(w)
    assert w.container.connect(BUILDER, FEED) == "timeout"
    assert w.container.connect(BUILDER, 443) == "open"


def start_script(text):
    path = Path("/persistent/start.sh")
    stub(path, text)
    return Path("/persistent/started")


def wait_for(path):
    deadline = time.monotonic() + 5
    while not path.exists():
        assert time.monotonic() < deadline, f"no {path}"
        time.sleep(0.05)


def test_8645_rule_is_added_before_start_sh(w):
    started = start_script("#!/bin/sh\ntouch /persistent/started\n")
    ready(w)
    wait_for(started)
    (call,) = podman_calls(w, "exec", "-d")
    assert "-A OUTPUT -p tcp -m tcp --dport 8645 -j DROP" in call["rules"].splitlines()


def test_start_sh_runs_detached_and_only_if_present(w):
    ready(w)
    time.sleep(0.5)
    assert not Path("/persistent/started").exists()

    w.container("iptables", "-F")
    started = start_script("#!/bin/bash\ntouch /persistent/started\nsleep 8\n")
    assert init_container(w).returncode == 0
    assert w.took < 6
    wait_for(started)


def test_failing_start_sh_does_not_fail_the_unit(w):
    started = start_script("#!/bin/sh\ntouch /persistent/started\nexit 1\n")
    ready(w)
    wait_for(started)
    (w.stubs / "exec-fails").touch()
    assert init_container(w).returncode == 0


# The mode switch


def test_toggle_refuses_production_without_8645_rule(w):
    ready(w)
    w.container("iptables", "-D", "OUTPUT", "-p", "tcp", "--dport", FEED, "-j", "DROP")
    result = toggle(w)
    assert result.returncode != 0
    assert "8645" in result.stdout
    assert STATE.read_text() == "maintenance\n"

    w.box.serve(f"0.0.0.0:{ROUTE}")
    assert w.net.connect(BOX, ROUTE, source=BUILDER) == "timeout"
    w.container("iptables", "-A", "OUTPUT", "-p", "tcp", "--dport", FEED, "-j", "DROP")
    to_production(w)
    assert w.net.connect(BOX, ROUTE, source=BUILDER) == "open"


def test_toggle_ends_every_connection_that_maintenance_allows(w):
    """The switch deletes the conntrack entries of the ports in toggle-config's list."""
    ready(w)
    opened = set()
    for chain in "MAINTENANCE_IN", "MAINTENANCE_OUT":
        for rule in w.box("iptables", "-S", chain).stdout.splitlines():
            if rule.startswith("-A") and "--ctstate NEW" in rule:
                words = shlex.split(rule)
                opened.add((words[words.index("-p") + 1], words[words.index("--dport") + 1]))
            else:
                assert rule.startswith("-N") or "--ctstate RELATED,ESTABLISHED" in rule, rule
    config = JIT / "mkosi.extra/etc/bob/toggle-config"
    script = '. "$1"; printf "%s\\n" "${MAINTENANCE_ENDPOINTS[@]}"'
    lines = run("bash", "-c", script, "bash", config).stdout.splitlines()
    listed = {tuple(line.split(":")[:2]) for line in lines}
    # 8080 is the key registration on the host, not the container's.
    assert ("tcp", "443") in opened
    assert opened - {("tcp", "8080")} == listed


def test_toggle_l1_check_is_unchanged(w):
    # The file was written by the script as it was before the optional variables.
    image("flashbox-l1")
    firewall(w)
    assert init_container(w).returncode == 0
    (w.stubs / "nsenter.log").unlink()
    to_production(w)
    checks = (w.stubs / "nsenter.log").read_text().replace(str(w.container.pid), "PID")
    assert checks == (DATA / "flashbox-l1-toggle-checks.txt").read_text()


def test_route_port_is_open_to_builders_in_production_only(w):
    ready(w)
    w.box.serve(f"0.0.0.0:{ROUTE}")
    assert w.net.connect(BOX, ROUTE, source=BUILDER) == "timeout"
    to_production(w)
    assert w.net.connect(BOX, ROUTE, source=BUILDER) == "open"
    assert w.net.connect(BOX, ROUTE, source=STRANGER) == "timeout"

    assert toggle(w).returncode == 0
    assert STATE.read_text() == "stopped\n"
    assert w.net.connect(BOX, ROUTE, source=BUILDER) == "timeout"
    # Maintenance only 300 s later.
    STOPPED_AT.write_text(str(int(time.time()) - 290))
    result = toggle(w)
    assert result.returncode != 0 and "Must wait" in result.stdout
    assert STATE.read_text() == "stopped\n"

    STOPPED_AT.write_text(str(int(time.time()) - 301))
    assert toggle(w).returncode == 0
    assert STATE.read_text() == "maintenance\n"
    assert w.net.connect(BOX, ROUTE, source=BUILDER) == "timeout"


# The builder picks its source port. With 9000 or 443, the router's packets look
# like the box's own new connections, which are allowed always or in maintenance.
@pytest.mark.parametrize("source_port", [0, 9000, 443])
def test_open_streams_are_cut_when_leaving_production(w, source_port):
    ready(w)
    w.box.serve(f"0.0.0.0:{ROUTE}")
    to_production(w)
    ask = w.net.stream(BOX, ROUTE, BUILDER, source_port)
    assert ask() == "echo"

    # An answer on its way while the mode changes: the box sends it again and again.
    w.net("iptables", "-A", "INPUT", "-s", BOX, "-j", "DROP")
    assert ask() == "silence"
    assert toggle(w).returncode == 0
    w.net("iptables", "-F", "INPUT")
    time.sleep(2)
    assert ask() == "silence"
    STOPPED_AT.write_text("0")
    assert toggle(w).returncode == 0
    time.sleep(2)
    assert ask() == "silence"


# What the container can reach, by the ports it picks

# Every port of the firewall rules, and one that no rule names. pasta can't open the
# ones below 1024 on the host, so from those the container sends no UDP.
PORTS = [22, 53, 80, 123, 443, 853, 4460, 8080, 8081, 8545, 8551, 8645, 8745, 9000,
         10022, 27017, 27018, 30303, 40000, 50051]  # fmt: skip


class Probe:
    def __init__(self, ns, mine, theirs, extra):
        args = (json.dumps(a) for a in (mine, theirs, PORTS, extra))
        self.process = ns.start("python3", "-c", PROBE, *args, stdin=subprocess.PIPE)

    def arrived(self):
        """What has arrived since the last call. Unanswered calls start again."""
        self.process.stdin.write("\n")
        self.process.stdin.flush()
        return set(json.loads(self.process.stdout.readline()))


@pytest.fixture
def probes(p):
    """Both ends send and call all the time, from the first mode on."""
    start_pasta(p)
    ready(p)
    p.outside = Probe(p.net, [BUILDER, STRANGER, METRICS], [BOX], 40001)
    p.inside = Probe(p.container, [BOX], [BUILDER, STRANGER, METRICS], 40002)
    return p


def crossed(w, seconds=3):
    """(what has come out of the container, what has got in) from now on."""
    time.sleep(0.5)  # what was already on its way
    w.outside.arrived(), w.inside.arrived()
    time.sleep(seconds)
    return w.outside.arrived(), w.inside.arrived()


def test_container_exchanges_nothing_in_production(probes):
    """Nothing else holds the host's ports here, as when a service restarts."""
    out, into = crossed(probes)
    # The probes work: DNS, HTTPS and reth's p2p in maintenance, and SSH from outside.
    assert {"udp 40002>53", "tcp 40002>443", "udp 30303>30303", "tcp 40002>30303"} <= out
    assert {"tcp 40001>10022", "udp 40001>30303", "udp 53>40000"} <= into

    to_production(probes)
    assert crossed(probes) == (set(), set())
    assert toggle(probes).returncode == 0
    assert crossed(probes) == (set(), set())


def test_firewall_alone_keeps_the_container_in(probes):
    """Without the rules in its own namespace, and with connections from before."""
    to_production(probes)
    probes.container("iptables", "-F")
    out, _ = crossed(probes)
    assert out == set()


def test_host_services_keep_their_ports_in_production(p):
    ready(p)
    to_production(p)
    p.net.serve(f"{STRANGER}:9000", f"{STRANGER}:4460", f"{BUILDER}:{FEED}", f"{METRICS}:443")
    p.box.serve("0.0.0.0:9000")
    assert p.box.connect(STRANGER, 9000, user="lighthouse") == "open"
    assert p.box.connect(STRANGER, 4460, user="lighthouse") == "open"
    assert p.box.connect(BUILDER, FEED, user="jit-router") == "open"
    assert p.box.connect(METRICS, 443) == "open"
    assert p.net.connect(BOX, 9000, source=STRANGER) == "open"


def test_operators_session_on_the_host_works_in_production(p):
    ready(p)
    to_production(p)
    p.box.start("python3", "-c", SESSION)
    ask = p.net.stream(BOX, 22, STRANGER)
    assert [ask(), ask()] == ["echo", "echo"]


@pytest.mark.parametrize("protocol", ["udp", "tcp"])
def test_toggle_refuses_production_without_the_9000_source_rule(w, protocol):
    ready(w)
    rule = ["OUTPUT", "-p", protocol, "--sport", "9000", "-j", "DROP"]
    w.container("iptables", "-D", *rule)
    result = toggle(w)
    assert result.returncode != 0
    assert "--sport 9000" in result.stdout
    assert STATE.read_text() == "maintenance\n"
    w.container("iptables", "-A", *rule)
    to_production(w)


# The host's own ports


def test_only_root_and_router_reach_8081(w):
    ready(w)
    w.box.serve(f"127.0.0.1:{HTTP}")
    for user, expected in {
        "root": "open",
        "jit-router": "open",
        "searcher": "refused",
        "lighthouse": "refused",
        "delay-pipe": "refused",
    }.items():
        assert w.box.connect("127.0.0.1", HTTP, user=user) == expected, user


def test_container_cannot_reach_the_routers_ports_on_the_host(w):
    # Any address of the host, among them the one behind the container's gateway.
    ready(w)
    w.box.serve(*(f"0.0.0.0:{port}" for port in (ROUTE, HTTP, ATTESTED, RETH)))

    def check():
        for address in BOX, "127.0.0.1":
            for port in ROUTE, HTTP, ATTESTED:
                assert w.box.connect(address, port, user="searcher") == "refused", (address, port)

    check()
    to_production(w)
    check()
    assert toggle(w).returncode == 0
    check()


def test_8545_is_for_the_host_only(w):
    ready(w)
    w.box.serve(f"0.0.0.0:{RETH}")
    for _ in "maintenance", "production":
        assert w.box.connect("127.0.0.1", RETH, user="jit-router") == "open"
        assert w.net.connect(BOX, RETH, source=BUILDER) == "timeout"
        assert w.net.connect(BOX, HTTP, source=BUILDER) == "timeout"
        if STATE.read_text() == "maintenance\n":
            to_production(w)


# The limits: a burst at once, then a rate for the 0.8 s the clients wait, or for
# longer on a slow machine, hence the wide upper bounds.


def test_8745_one_address_cannot_use_up_the_limit(w):
    ready(w)
    w.box.serve(f"0.0.0.0:{ATTESTED}", "0.0.0.0:22", "0.0.0.0:10022")
    ask = w.net.stream(BOX, ATTESTED, STRANGER)
    time.sleep(2)

    # 8 at once, then 2 per second.
    results = w.net.connect(BOX, ATTESTED, source=STRANGER, count=100)
    assert set(results) == {"open", "timeout"}
    assert 8 <= results.count("open") <= 13
    for _ in range(3):
        flood = w.net.connect(BOX, ATTESTED, source=STRANGER, count=100)
        assert flood.count("open") <= 5
        assert w.net.connect(BOX, ATTESTED, source=BUILDER) == "open"
    # The flooding address still has its open connection, and the operator's ports.
    assert ask() == "echo"
    assert w.net.connect(BOX, 22, source=STRANGER) == "open"
    assert w.net.connect(BOX, 10022, source=STRANGER) == "open"
    time.sleep(2)
    assert w.net.connect(BOX, ATTESTED, source=STRANGER) == "open"


def test_8745_new_connections_are_limited_in_total(w):
    ready(w)
    w.box.serve(f"0.0.0.0:{ATTESTED}")
    sources = [f"198.51.100.{i}" for i in range(20, 40)]
    for source in sources:
        w.net("ip", "addr", "add", f"{source}/32", "dev", "box")
    ask = w.net.stream(BOX, ATTESTED, STRANGER)
    time.sleep(2)

    # 5 from each address, which its own limit allows. 16 at once, then 8 per second.
    results = w.net.connect(BOX, ATTESTED, source=",".join(sources), count=100)
    assert set(results) == {"open", "timeout"}
    assert 16 <= results.count("open") <= 40
    assert ask() == "echo"


def test_outgoing_connections_never_get_the_route_port(w):
    # run.sh has applied the image's setting to this container's own namespace.
    # The program also listens on 50051 there, as the router does.
    here = run("python3", "-c", LOCAL_PORTS).stdout.strip()
    assert here == "50050,50052,Cannot assign requested address"
    # A new namespace is without it.
    assert w.box("python3", "-c", LOCAL_PORTS).stdout.strip() == "50050,50051,50052"


# The image


def test_nothing_else_sets_the_reserved_ports():
    # It is one list, and the last file that sets it wins.
    files = [
        p for d in ("shared", "modules", "mkosi.profiles") for p in (REPO / d).rglob("*")
        if p.is_file() and "ip_local_reserved_ports" in p.read_text(errors="ignore")
    ]  # fmt: skip
    assert files == [JIT / "mkosi.extra/etc/sysctl.d/95-jit-router.conf"]


def test_input_only_proxy_is_masked(tmp_path):
    root = tmp_path / "root"
    shutil.copytree(REPO / "shared/mkosi.extra", root, symlinks=True)
    for module in "common", "flashbox-l1", "flashbox-jit", "observability":  # as in images/
        shutil.copytree(FLASHBOX / module / "mkosi.extra", root, dirs_exist_ok=True)
    # Whatever the image's own settings are.
    shutil.rmtree(root / "etc/jit-router", ignore_errors=True)
    write_valid(root / "etc/jit-router")
    # Users and the like aren't needed here.
    chroot = tmp_path / "bin/mkosi-chroot"
    chroot.parent.mkdir()
    stub(chroot, '#!/bin/sh\n[ "$1" != systemctl ] || { shift; systemctl --root="$BUILDROOT" "$@"; }\n')
    path = f"{chroot.parent}:{os.environ['PATH']}"
    env = {**os.environ, "SRCDIR": str(REPO), "BUILDROOT": str(root), "PATH": path}
    run("bash", JIT / "mkosi.postinst", env=env)

    # The image has no machine ID, so systemd applies the presets at every boot, and
    # Debian's enable everything.
    run("systemctl", f"--root={root}", "preset-all")
    assert "searcher-container.service" in os.listdir(
        root / "etc/systemd/system/minimal.target.wants"
    )
    state = run("systemctl", f"--root={root}", "is-enabled", "input-only-proxy.service", check=False)
    assert state.stdout.strip() == "masked"

    # Nothing else runs the proxy or its setup.
    for program in b"setup-input-directory", b"bin/input-only-proxy":
        files = [p for p in root.rglob("*") if p.is_file()]
        assert [p for p in files if program in p.read_bytes()] == [], program


def test_kernel_snippet_is_part_of_the_build():
    (line,) = [
        line for line in (JIT / "mkosi.conf").read_text().splitlines()
        if "KERNEL_CONFIG_SNIPPETS_JIT=" in line
    ]  # fmt: skip
    snippet = REPO / line.split("=")[-1] / "60-flashbox-jit"
    options = set(shlex.split(snippet.read_text(), comments=True))
    for match in "OWNER", "LIMIT", "HASHLIMIT":
        assert f"CONFIG_NETFILTER_XT_MATCH_{match}=y" in options
