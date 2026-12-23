import fcntl
import grp
import hashlib
import multiprocessing
import os
import random
import shutil
import stat
import subprocess
import tempfile
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

PREPARE = (
    Path(__file__).parents[2]
    / "modules/flashbox/flashbox-jit/mkosi.extra/usr/lib/jit-router/prepare"
)
ROUTER = b"#!/bin/sh\necho router\n" * 1000
SHA = hashlib.sha256(ROUTER).hexdigest()
KEY = b"ssh-example AAAAexamplekey"
SECRET = "root-only-secret"
MIB = 1024 * 1024


def make_box(root):
    root.chmod(0o755)  # uid 1000 has to reach its folder
    b = SimpleNamespace(
        root=root,
        persistent=root / "persistent",
        uploads=root / "persistent/searcher/jit-router",
        store=root / "persistent/jit-router-verified",
        etc=root / "etc/jit-router",
        run_dir=root / "run/jit-router",
        state=root / "etc/state",
        lock=root / "etc/lock",
        key=root / "etc/searcher_key",
    )
    b.upload = b.uploads / SHA
    b.stored = b.store / SHA
    b.bin = b.run_dir / "bin"
    b.env = b.run_dir / "env"
    b.uploads.mkdir(parents=True)
    b.store.mkdir(mode=0o700)
    (b.etc / "settings").mkdir(parents=True)
    (root / "run").mkdir()
    (b.etc / "pins").write_text(f"{SHA}  jit-router\n")
    # No newline at the end: the next file must still start on its own line.
    (b.etc / "settings/common.env").write_text("EXAMPLE_COMMON=1\nEXAMPLE_REGION=none")
    for location in ["staging-us", "us", "eu", "ap"]:
        (b.etc / f"settings/{location}.env").write_text(f"EXAMPLE_REGION={location}")
    b.state.write_text("maintenance\n")
    b.key.write_bytes(KEY)
    os.chown(b.persistent / "searcher", 1000, 1000)
    os.chown(b.uploads, 1000, 1000)
    operator_file(b.uploads / "location", b"us\n")
    return b


@pytest.fixture
def box():
    # Not tmp_path: its parents are closed to uid 1000.
    root = Path(tempfile.mkdtemp())
    yield make_box(root)
    shutil.rmtree(root)


@pytest.fixture
def small_box():
    """A box on a small file system that a test can fill."""
    root = Path(tempfile.mkdtemp(dir="/dev/shm"))
    b = make_box(root)
    b.run_dir = Path(tempfile.mkdtemp())
    b.bin = b.run_dir / "bin"
    b.env = b.run_dir / "env"
    yield b
    shutil.rmtree(root)
    shutil.rmtree(b.run_dir)


def operator_file(path, content):
    path.write_bytes(content)
    os.chown(path, 1000, 1000)


def environment(box, **env):
    return {
        **os.environ,
        "PERSISTENT": str(box.persistent),
        "ETC_DIR": str(box.etc),
        "RUN_DIR": str(box.run_dir),
        "STATE_FILE": str(box.state),
        "LOCK_FILE": str(box.lock),
        "KEY_FILE": str(box.key),
        **env,
    }


def prepare(box, **env):
    return subprocess.run(
        [PREPARE], env=environment(box, **env), capture_output=True, text=True, timeout=60
    )


def start(box, **env):
    result = prepare(box, **env)
    assert result.returncode == 0, result.stderr
    assert (box.bin / "jit-router").read_bytes() == ROUTER
    return result


def assert_failed(box, result, code):
    assert result.returncode == code, result.stderr
    assert result.stderr.startswith("prepare: ")
    left = sorted(p.name for p in box.run_dir.iterdir())
    assert left in ([], ["accepted"])


def settings(box):
    """The variables as systemd reads them: the last value wins."""
    lines = [line for line in box.env.read_text().splitlines() if line]
    return dict(line.split("=", 1) for line in lines)


def stub(box, name, script):
    """A PATH where `name` is a script; $REAL is the real command."""
    stubs = box.root / "stubs"
    stubs.mkdir(exist_ok=True)
    (stubs / name).write_text(f"#!/bin/bash\nREAL={shutil.which(name)}\n{script}\n")
    (stubs / name).chmod(0o755)
    return {"PATH": f"{stubs}:{os.environ['PATH']}"}


# The binary


def test_matching_upload_is_installed_stored_and_removed(box):
    operator_file(box.upload, ROUTER)
    result = start(box)
    assert result.stderr == ""
    installed = (box.bin / "jit-router").stat()
    assert (installed.st_uid, installed.st_gid) == (0, 0)
    assert stat.S_IMODE(installed.st_mode) == 0o555
    assert box.stored.read_bytes() == ROUTER
    assert box.stored.stat().st_uid == 0
    assert not box.upload.exists()
    assert sorted(p.name for p in box.run_dir.iterdir()) == ["accepted", "bin", "env"]


def test_router_user_can_reach_the_binary_and_others_cannot(box):
    operator_file(box.upload, ROUTER)
    start(box)
    def read_as(user):
        command = ["setpriv", f"--reuid={user}", f"--regid={user}", "--clear-groups"]
        command += ["cat", box.bin / "jit-router"]
        return subprocess.run(command, capture_output=True).returncode
    assert read_as("jit-router") == 0
    assert read_as("searcher") != 0


def test_second_start_uses_the_stored_copy(box):
    operator_file(box.upload, ROUTER)
    start(box)
    assert not box.upload.exists()
    start(box)


def test_upload_left_beside_a_good_stored_copy_is_removed(box):
    box.stored.write_bytes(ROUTER)
    operator_file(box.upload, ROUTER)
    start(box)
    assert not box.upload.exists()


def test_tampered_stored_copy_is_rejected(box):
    box.stored.write_bytes(ROUTER + b"x")
    assert_failed(box, prepare(box), 11)
    operator_file(box.upload, ROUTER)
    start(box)
    assert box.stored.read_bytes() == ROUTER


def test_wrong_hash_exits_11_and_keeps_the_upload(box):
    operator_file(box.upload, ROUTER[:-1])
    assert_failed(box, prepare(box), 11)
    assert box.upload.read_bytes() == ROUTER[:-1]
    assert not box.stored.exists()


def test_failure_removes_what_an_earlier_start_installed(box):
    operator_file(box.upload, ROUTER)
    start(box)
    box.stored.write_bytes(b"other")
    assert_failed(box, prepare(box), 11)


def test_missing_exits_10(box):
    assert_failed(box, prepare(box), 10)


@pytest.mark.parametrize(
    "kind", ["symlink_to_shadow", "symlinked_parent", "fifo", "directory", "over_256_mib"]
)
def test_hostile_upload_is_refused_quickly(box, kind):
    private = box.root / "private"
    private.mkdir(mode=0o700)
    (private / SHA).write_bytes(ROUTER)
    (private / "location").write_text(SECRET)
    codes = {11}
    if kind == "symlink_to_shadow":
        box.upload.symlink_to("/etc/shadow")
    elif kind == "symlinked_parent":
        shutil.rmtree(box.uploads)
        box.uploads.symlink_to(private)
        codes = {12}  # location is behind the same link
    elif kind == "fifo":
        os.mkfifo(box.upload)
        os.chown(box.upload, 1000, 1000)
    elif kind == "directory":
        box.upload.mkdir()
    elif kind == "over_256_mib":
        operator_file(box.upload, b"")
        os.truncate(box.upload, 256 * MIB + 1)
    began = time.monotonic()
    result = prepare(box)
    assert time.monotonic() - began < 5
    assert result.returncode in codes, result.stderr
    assert_failed(box, result, result.returncode)
    output = result.stdout + result.stderr
    assert SECRET not in output
    assert SHA not in output
    assert not any(line in output for line in Path("/etc/shadow").read_text().splitlines())
    assert (private / SHA).read_bytes() == ROUTER
    assert not box.stored.exists()


@pytest.mark.parametrize("kind", ["symlink", "fifo", "directory", "over_256_mib"])
def test_hostile_stored_copy_is_refused_quickly(box, kind):
    elsewhere = box.root / "elsewhere"
    elsewhere.write_bytes(ROUTER)
    if kind == "symlink":
        box.stored.symlink_to(elsewhere)
    elif kind == "fifo":
        os.mkfifo(box.stored)
    elif kind == "directory":
        box.stored.mkdir()
    elif kind == "over_256_mib":
        box.stored.touch()
        os.truncate(box.stored, 256 * MIB + 1)
    began = time.monotonic()
    assert_failed(box, prepare(box), 11)
    assert time.monotonic() - began < 5
    # A good upload still works, whatever was planted.
    operator_file(box.upload, ROUTER)
    start(box)


def lie_about_type(box):
    """A stat that calls the upload a regular file, as if it were swapped after the check."""
    return stub(
        box, "stat", f'[[ $* == *%F*{SHA} ]] && {{ echo "regular file"; exit; }}\nexec "$REAL" "$@"'
    )


@pytest.mark.parametrize("kind", ["symlink", "fifo"])
def test_upload_swapped_after_the_type_check_is_refused_quickly(box, kind):
    if kind == "symlink":
        operator_file(box.uploads / "good", ROUTER)
        box.upload.symlink_to("good")
    else:
        os.mkfifo(box.upload)
        os.chown(box.upload, 1000, 1000)
    began = time.monotonic()
    result = prepare(box, **lie_about_type(box))
    assert time.monotonic() - began < 5
    assert_failed(box, result, 11)


def test_copy_of_a_large_upload_stops_at_the_limit(box):
    operator_file(box.upload, b"")
    os.truncate(box.upload, 300 * MIB)
    sizes = box.root / "sizes"
    path = stub(box, "cat", f'"$REAL" "$@" | tee >(wc -c >>{sizes})')
    assert_failed(box, prepare(box, **path), 11)
    time.sleep(0.5)
    assert max(int(n) for n in sizes.read_text().split()) == 256 * MIB + 1


RACE_GOOD = b"g" * (8 * MIB)
RACE_BAD = b"b" * (8 * MIB)


def swap_forever(path, scratch):
    """Rewrites the upload in place and replaces it, without a pause for the reader."""
    while True:
        for content in (RACE_GOOD, RACE_BAD):
            fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o644)
            os.pwrite(fd, content, 0)
            os.close(fd)
            time.sleep(random.uniform(0, 0.02))
        for content in (RACE_GOOD, RACE_BAD):
            scratch.write_bytes(content)
            os.rename(scratch, path)
            time.sleep(random.uniform(0, 0.02))


def test_swap_during_copy_cannot_pass(box):
    good, bad = (hashlib.sha256(c).hexdigest() for c in (RACE_GOOD, RACE_BAD))
    upload = box.uploads / good
    (box.etc / "pins").write_text(f"{good}  jit-router\n")
    # Records the hash of every copy: one that is neither file was torn by a swap.
    hashes = box.root / "hashes"
    path = stub(box, "sha256sum", f'"$REAL" "$@" | tee -a {hashes}')
    writer = multiprocessing.Process(target=swap_forever, args=(upload, box.uploads / "new"))
    writer.start()
    codes = Counter()
    try:
        for _ in range(200):
            result = prepare(box, **path)
            codes[result.returncode] += 1
            if result.returncode == 0:
                assert (box.bin / "jit-router").read_bytes() == RACE_GOOD
                assert (box.store / good).read_bytes() == RACE_GOOD
                (box.store / good).unlink()
            else:
                assert result.returncode in (10, 11), result.stderr
                assert_failed(box, result, result.returncode)
                assert not (box.store / good).exists()
    finally:
        writer.kill()
        writer.join()
    key = hashlib.sha256(KEY).hexdigest()
    copies = [line.split()[0] for line in hashes.read_text().splitlines()]
    copies = [h for h in copies if h != key]
    torn = sum(h not in (good, bad) for h in copies)
    print(f"exit codes {dict(codes)}, {len(copies)} copies, {torn} torn by a swap")
    assert torn > 0
    assert codes[0] > 0 and codes[11] > 0


def test_store_replaces_a_planted_link(box):
    target = box.root / "target"
    target.write_text("untouched")
    box.stored.symlink_to(target)
    operator_file(box.upload, ROUTER)
    start(box)
    assert target.read_text() == "untouched"
    assert not box.stored.is_symlink()
    assert box.stored.read_bytes() == ROUTER


def fill(directory):
    with open(directory / "filler", "wb") as f:
        for size in (MIB, 4096):
            try:
                while True:
                    f.write(b"\0" * size)
                    f.flush()
            except OSError:
                pass


def test_full_disk_still_starts_from_the_stored_copy(small_box):
    small_box.stored.write_bytes(ROUTER)
    fill(small_box.persistent)
    start(small_box)


def test_full_disk_starts_from_the_upload_and_keeps_it(small_box):
    operator_file(small_box.upload, ROUTER)
    fill(small_box.persistent)
    result = start(small_box)
    assert "could not be stored" in result.stderr
    assert small_box.upload.read_bytes() == ROUTER
    assert list(small_box.store.iterdir()) == []


@pytest.mark.parametrize("command", ["cp", "sync"])
def test_blocking_disk_still_starts_from_the_upload_and_keeps_it(box, command):
    operator_file(box.upload, ROUTER)
    began = time.monotonic()
    result = start(box, **stub(box, command, "sleep 300"))
    assert time.monotonic() - began < 45
    assert result.stderr == "prepare: jit-router could not be stored, so its upload is kept\n"
    assert box.upload.read_bytes() == ROUTER
    assert list(box.store.iterdir()) == []


def test_leftover_of_an_interrupted_store_is_removed(box):
    (box.store / "tmp.0123456789").write_text("partial")
    operator_file(box.upload, ROUTER)
    start(box)
    assert [p.name for p in box.store.iterdir()] == [SHA]


def test_upload_is_deleted_with_the_rights_of_the_operator(box):
    operator_file(box.upload, ROUTER)
    os.chown(box.uploads, 0, 0)
    result = start(box)
    assert "could not be removed" in result.stderr
    assert box.upload.exists()


def test_commands_with_the_rights_of_the_operator_never_hold_the_log(box):
    """prepare's own output goes to the raw log, which the operator only gets later."""
    operator_file(box.upload, ROUTER)
    seen = box.root / "seen"
    seen.mkdir()
    seen.chmod(0o777)
    env = {}
    for name in ["stat", "dd", "rm"]:
        script = f'[ "$(id -u)" != 1000 ] || readlink /proc/$$/fd/* >>{seen}/{name}\n'
        env = stub(box, name, script + 'exec "$REAL" "$@"')
    log = box.root / "raw.log"
    with open(log, "ab") as output:
        result = subprocess.run(
            [PREPARE], env=environment(box, **env), stdout=output, stderr=output, timeout=60
        )
    assert result.returncode == 0
    assert sorted(p.name for p in seen.iterdir()) == ["dd", "rm", "stat"]
    for file in seen.iterdir():
        assert str(log) not in file.read_text().splitlines(), file.name


def test_other_pinned_files_are_installed_beside_the_router(box):
    data = b'{"example": true}'
    sha = hashlib.sha256(data).hexdigest()
    with open(box.etc / "pins", "a") as pins:
        pins.write(f"{sha}  universe.json\n")
    operator_file(box.upload, ROUTER)
    assert_failed(box, prepare(box), 10)
    operator_file(box.uploads / sha, data)
    start(box)
    assert (box.bin / "universe.json").read_bytes() == data
    assert stat.S_IMODE((box.bin / "universe.json").stat().st_mode) == 0o444


@pytest.mark.parametrize(
    "pins",
    [
        "",
        f"{SHA}  other\n",
        f"{SHA[:-1]}  jit-router\n",
        f"{SHA}  ../jit-router\n",
        f"{SHA}  jit-router\n{'0' * 64}  jit-router\n",
    ],
)
def test_bad_pins_fail(box, pins):
    (box.etc / "pins").write_text(pins)
    operator_file(box.upload, ROUTER)
    assert_failed(box, prepare(box), 1)


# The settings


def test_readme_gives_the_hash_of_the_operators_key(box):
    """tdx-init writes the key's type and base64 text, without the comment or a newline."""
    readme = (Path(__file__).parents[2] / "modules/flashbox/flashbox-jit/readme.md").read_text()
    (command,) = [
        line.strip() for line in readme.splitlines()
        if line.strip().endswith("operator.pub | sha256sum")
    ]  # fmt: skip
    key = "ssh-mldsa44-ed25519 AAAAE3NzaC1tbGRzYTQ0LWVkMjU1MTkAAAVA" + "k" * 1792
    box.key.write_text(key)
    (box.root / "operator.pub").write_text(key + " operator@example with a comment\n")
    box.stored.write_bytes(ROUTER)
    start(box)
    result = subprocess.run(
        ["bash", "-c", command], cwd=box.root, capture_output=True, text=True, check=True
    )
    assert result.stdout.split()[0] == settings(box)["JIT_OPERATOR_KEY_SHA256"]


@pytest.fixture
def ready(box):
    box.stored.write_bytes(ROUTER)
    return box


@pytest.mark.parametrize("content", [b"eu", b"eu\n", b"eu\r\n", b"\r\neu\r\n\r\n"])
def test_location_accepts_crlf_and_newline(ready, content):
    operator_file(ready.uploads / "location", content)
    start(ready)
    assert settings(ready)["JIT_BOX_LOCATION"] == "eu"
    assert settings(ready)["EXAMPLE_REGION"] == "eu"
    assert (ready.run_dir / "accepted/location").read_text() == "eu\n"


@pytest.mark.parametrize(
    "content",
    [None, b"", b"mars\n", b"common\n", b"../settings/us\n", b"us\neu\n", b"us\0\n", b"us\n" * 2000],
)
def test_unknown_location_exits_12(ready, content):
    (ready.uploads / "location").unlink()
    if content is not None:
        operator_file(ready.uploads / "location", content)
    result = prepare(ready)
    assert_failed(ready, result, 12)
    assert "mars" not in result.stderr


@pytest.mark.parametrize("name,code", [("location", 12), ("paused", 13)])
@pytest.mark.parametrize("kind", ["symlink", "root_only", "fifo", "directory", "large"])
def test_hostile_setting_is_refused_without_its_content(ready, name, code, kind):
    secret = ready.root / "secret"
    secret.write_text(SECRET + "\n")
    secret.chmod(0o600)
    path = ready.uploads / name
    path.unlink(missing_ok=True)
    if kind == "symlink":
        path.symlink_to(secret)
    elif kind == "root_only":
        shutil.copy(secret, path)
    elif kind == "fifo":
        os.mkfifo(path)
    elif kind == "directory":
        path.mkdir()
    elif kind == "large":
        operator_file(path, b"\n" * 4097)
    began = time.monotonic()
    result = prepare(ready)
    assert time.monotonic() - began < 5
    assert_failed(ready, result, code)
    assert SECRET not in result.stdout + result.stderr


def test_paused_joins_lines_ignores_blanks_and_crlf(ready):
    operator_file(ready.uploads / "paused", b"CURVE\r\n\r\n\nBAL_STABLE")
    start(ready)
    assert "JIT_OPERATOR_PAUSED=CURVE,BAL_STABLE" in ready.env.read_text().splitlines()
    assert (ready.run_dir / "accepted/paused").read_text() == "CURVE,BAL_STABLE\n"


def test_no_paused_file_pauses_nothing(ready):
    start(ready)
    assert settings(ready)["JIT_OPERATOR_PAUSED"] == ""


@pytest.mark.parametrize("line", ["A B", "A=B", "A,B", "A" * 41, "$(id)", "É", "A\0B", "A\rB"])
def test_bad_paused_line_exits_13_without_echoing_it(ready, line):
    operator_file(ready.uploads / "paused", f"CURVE\n\n{line}\n".encode())
    result = prepare(ready)
    assert_failed(ready, result, 13)
    assert result.stderr == "prepare: line 3 of paused is invalid\n"


def test_env_file_has_the_settings_in_order_and_is_private(ready):
    start(ready)
    lines = [line for line in ready.env.read_text().splitlines() if line]
    assert [line.split("=")[0] for line in lines] == [
        "EXAMPLE_COMMON", "EXAMPLE_REGION", "EXAMPLE_REGION",
        "JIT_BOX_LOCATION", "JIT_OPERATOR_PAUSED", "JIT_OPERATOR_KEY_SHA256",
    ]
    s = ready.env.stat()
    assert (s.st_uid, s.st_gid) == (0, grp.getgrnam("jit-router").gr_gid)
    assert stat.S_IMODE(s.st_mode) == 0o640


def test_env_has_the_operator_key_hash(ready):
    start(ready)
    assert settings(ready)["JIT_OPERATOR_KEY_SHA256"] == hashlib.sha256(KEY).hexdigest()


def test_missing_operator_key_fails(ready):
    ready.key.unlink()
    result = prepare(ready)
    assert result.returncode == 1
    assert not ready.env.exists()
    assert not ready.bin.exists()


def test_settings_and_binary_errors_both_show(box):
    operator_file(box.uploads / "location", b"mars")
    operator_file(box.uploads / "paused", b"A B")
    result = prepare(box)
    assert_failed(box, result, 12)
    assert result.stderr.splitlines() == [
        "prepare: location is missing or unknown",
        "prepare: line 1 of paused is invalid",
        "prepare: jit-router is missing",
    ]


PAUSED_UNREADABLE = "prepare: paused is not a readable file of at most 4 KiB"
STAT_FAILURES = {
    "hangs": "sleep 60",
    "io_error": """echo "stat: cannot statx 'x': Input/output error" >&2; exit 1""",
    "silent": "exit 1",
    "cannot_run": 'echo "stat: No such file or directory" >&2; exit 127',
}


def break_stat(box, name, failure):
    return stub(
        box, "stat", f'[[ ${{*: -1}} == */{name} ]] && {{ {STAT_FAILURES[failure]}; }}\nexec "$REAL" "$@"'
    )


@pytest.mark.parametrize("failure", STAT_FAILURES)
def test_failed_check_of_paused_does_not_unpause(ready, failure):
    operator_file(ready.uploads / "paused", b"CURVE\n")
    start(ready)
    result = prepare(ready, **break_stat(ready, "paused", failure))
    assert_failed(ready, result, 13)
    assert result.stderr.splitlines() == [PAUSED_UNREADABLE]
    assert (ready.run_dir / "accepted/paused").read_text() == "CURVE\n"


def test_dangling_link_at_paused_is_not_absence(ready):
    (ready.uploads / "paused").symlink_to("nowhere")
    assert_failed(ready, prepare(ready), 13)


@pytest.mark.parametrize("kind", ["unsearchable", "dangling", "loop", "link", "file"])
def test_unusable_upload_directory_is_not_absence(ready, kind):
    """For paused and for the binary. A link inside the container can resolve differently here."""
    ready.stored.unlink()
    if kind == "unsearchable":
        os.chown(ready.uploads, 0, 0)
        ready.uploads.chmod(0o700)
    else:
        ready.uploads.rename(ready.root / "moved")
        if kind == "dangling":
            ready.uploads.symlink_to("nowhere")
        elif kind == "loop":
            ready.uploads.symlink_to("jit-router")
        elif kind == "link":
            ready.uploads.symlink_to(ready.root / "moved")
        elif kind == "file":
            operator_file(ready.uploads, b"")
    result = prepare(ready)
    # The location is readable only through the working link.
    assert_failed(ready, result, 13 if kind == "link" else 12)
    assert result.stderr.splitlines()[-2:] == [
        PAUSED_UNREADABLE,
        "prepare: jit-router could not be read",
    ]
    assert not (ready.run_dir / "accepted").exists()


def test_missing_upload_directory_pauses_nothing(ready):
    ready.stored.unlink()
    shutil.rmtree(ready.uploads)
    result = prepare(ready)
    assert_failed(ready, result, 12)
    assert result.stderr.splitlines() == [
        "prepare: location is missing or unknown",
        "prepare: jit-router is missing",
    ]


@pytest.mark.parametrize("failure", ["io_error", "silent", "cannot_run"])
def test_binary_that_cannot_be_read_is_not_missing(box, failure):
    operator_file(box.upload, ROUTER)
    result = prepare(box, **break_stat(box, SHA, failure))
    assert_failed(box, result, 11)
    assert result.stderr == "prepare: jit-router could not be read\n"


def test_paused_that_cannot_be_split_into_lines_does_not_unpause(ready):
    operator_file(ready.uploads / "paused", b"CURVE\n")
    seen = ready.root / "seen"
    fail_second = f'[[ -e {seen} ]] && exit 1\ntouch {seen}\nexec "$REAL" "$@"'
    assert_failed(ready, prepare(ready, **stub(ready, "tr", fail_second)), 13)


# The mode


@pytest.mark.parametrize("state", ["production\n", "stopped\n", "", None])
def test_production_restart_uses_accepted_values(ready, state):
    operator_file(ready.uploads / "paused", b"CURVE\n")
    start(ready)
    before = ready.env.read_text()
    ready.state.unlink()
    if state is not None:
        ready.state.write_text(state)
    operator_file(ready.uploads / "paused", b"BAL_STABLE\n")
    operator_file(ready.uploads / "location", b"eu\n")
    start(ready)
    assert ready.env.read_text() == before
    ready.state.write_text("maintenance\n")
    start(ready)
    assert settings(ready)["JIT_OPERATOR_PAUSED"] == "BAL_STABLE"
    assert settings(ready)["JIT_BOX_LOCATION"] == "eu"


def test_accepted_values_survive_a_failed_change(ready):
    operator_file(ready.uploads / "paused", b"CURVE\n")
    start(ready)
    before = ready.env.read_text()
    operator_file(ready.uploads / "location", b"eu\n")
    operator_file(ready.uploads / "paused", b"A B\n")
    assert_failed(ready, prepare(ready), 13)
    ready.state.write_text("production\n")
    start(ready)
    assert ready.env.read_text() == before


def test_production_first_start_exits_14(ready):
    ready.state.write_text("production\n")
    assert_failed(ready, prepare(ready), 14)
    assert not (ready.run_dir / "accepted").exists()


def test_mode_is_read_after_a_running_switch_ends(ready):
    with open(ready.lock, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        process = subprocess.Popen([PREPARE], env=environment(ready), stderr=subprocess.PIPE)
        time.sleep(1)
        assert process.poll() is None
        ready.state.write_text("production\n")
    process.communicate(timeout=30)
    assert process.returncode == 14


def test_lock_is_held_for_the_settings_and_not_for_the_binary(ready):
    calls = ready.root / "calls"
    try_lock = f'flock -n {ready.lock} true && echo free >>{calls} || echo held >>{calls}\n'
    path = stub(ready, "tr", try_lock + 'exec "$REAL" "$@"')
    path = stub(ready, "sha256sum", try_lock + 'exec "$REAL" "$@"')
    start(ready, **path)
    assert calls.read_text().split() == ["held", "free", "free"]
