import os
import pwd
import stat
import subprocess
from pathlib import Path

import pytest

CHECK_DISK = (
    Path(__file__).parents[2]
    / "modules/flashbox/flashbox-jit/mkosi.extra/usr/lib/jit-router/check-disk"
)
DIRS = [
    "searcher",
    "searcher_logs",
    "delayed_logs",
    "lighthouse",
    "lighthouse_logs",
    "jit-router-verified",
    "input",
]


@pytest.fixture
def disk(tmp_path):
    path = tmp_path / "persistent"
    path.mkdir()
    return path


def check(disk, **env):
    return subprocess.run(
        [CHECK_DISK],
        env={**os.environ, "PERSISTENT": str(disk), **env},
        capture_output=True,
        text=True,
    )


def owner(path):
    return pwd.getpwuid(path.lstat().st_uid).pw_name


def mode(path):
    return stat.S_IMODE(path.lstat().st_mode)


def snapshot(root):
    """Everything a write, chown, chmod or create on the disk would change."""
    state = {}
    for path in [root, *root.rglob("*")]:
        s = path.lstat()
        content = None
        if stat.S_ISLNK(s.st_mode):
            content = os.readlink(path)
        elif stat.S_ISREG(s.st_mode):
            content = path.read_bytes()
        state[str(path)] = (
            s.st_mode, s.st_uid, s.st_gid, s.st_nlink,
            s.st_mtime_ns, s.st_ctime_ns, content,
        )
    return state


def assert_refused(disk, code, name):
    before = snapshot(disk)
    result = check(disk)
    assert result.returncode == 1, result.stderr
    assert result.stderr.splitlines() == [f"check-disk: refused {code} {name}"]
    assert snapshot(disk) == before


def test_empty_disk_passes_and_dirs_are_created(disk):
    result = check(disk)
    assert result.returncode == 0, result.stderr
    assert owner(disk / "searcher") == "searcher"
    assert owner(disk / "searcher_logs") == "searcher"
    assert owner(disk / "delayed_logs") == "delay-pipe"
    assert mode(disk / "delayed_logs") == 0o755
    assert owner(disk / "lighthouse") == "lighthouse"
    assert owner(disk / "lighthouse_logs") == "lighthouse"
    assert owner(disk / "jit-router-verified") == "root"
    assert mode(disk / "jit-router-verified") == 0o700
    assert not (disk / "delayed_logs/output.log").exists()


@pytest.mark.parametrize("name", DIRS)
def test_symlinked_entry_is_refused(disk, name):
    etc = os.stat("/etc")
    (disk / name).symlink_to("/etc")
    assert_refused(disk, "symlink", name)
    after = os.stat("/etc")
    assert (after.st_uid, after.st_gid, after.st_mode) == (etc.st_uid, etc.st_gid, etc.st_mode)


def test_any_other_top_level_symlink_is_refused(disk):
    (disk / "anything").symlink_to("nowhere")
    assert_refused(disk, "symlink", "anything")


def test_odd_names_are_escaped_on_one_line(disk):
    (disk / "a\nb \x1b").symlink_to("/etc")
    assert_refused(disk, "symlink", r"$'a\nb \E'")


@pytest.mark.parametrize("name", DIRS)
def test_file_where_a_directory_belongs_is_refused(disk, name):
    (disk / name).write_text("x")
    assert_refused(disk, "not-a-directory", name)


@pytest.mark.parametrize("target", ["/etc/passwd", "/nonexistent"])
def test_symlinked_output_log_is_refused(disk, target):
    (disk / "delayed_logs").mkdir()
    (disk / "delayed_logs/output.log").symlink_to(target)
    assert_refused(disk, "symlink", "delayed_logs/output.log")


def test_hard_linked_output_log_is_refused(disk):
    (disk / "delayed_logs").mkdir()
    (disk / "other").write_text("x")
    os.link(disk / "other", disk / "delayed_logs/output.log")
    assert (disk / "delayed_logs/output.log").stat().st_nlink == 2
    assert_refused(disk, "hard-linked", "delayed_logs/output.log")


@pytest.mark.parametrize("make", [os.mkdir, os.mkfifo])
def test_output_log_that_is_not_a_file_is_refused(disk, make):
    (disk / "delayed_logs").mkdir()
    make(disk / "delayed_logs/output.log")
    assert_refused(disk, "not-a-file", "delayed_logs/output.log")


def test_every_refusal_is_reported(disk):
    (disk / "searcher").write_text("x")
    (disk / "input").symlink_to("/etc")
    before = snapshot(disk)
    result = check(disk)
    assert result.returncode == 1
    assert sorted(result.stderr.splitlines()) == [
        "check-disk: refused not-a-directory searcher",
        "check-disk: refused symlink input",
    ]
    assert snapshot(disk) == before


def test_current_staging_layout_is_accepted(disk):
    for name in ["searcher", "searcher_logs", "delayed_logs", "lighthouse", "lighthouse_logs", "input"]:
        (disk / name).mkdir()
    log = disk / "delayed_logs/output.log"
    log.write_text("row\n")
    log.chmod(0o600)
    result = check(disk)
    assert result.returncode == 0, result.stderr
    assert owner(log) == "delay-pipe"
    assert mode(log) == 0o644
    assert log.read_text() == "row\n"


def test_contents_of_directories_are_left_alone(disk):
    (disk / "searcher").mkdir()
    (disk / "searcher/link").symlink_to("/etc/passwd")
    (disk / "searcher/file").write_text("x")
    (disk / "delayed_logs").mkdir()
    (disk / "delayed_logs/other").symlink_to("/etc")
    result = check(disk)
    assert result.returncode == 0, result.stderr
    assert owner(disk / "searcher/link") == "root"
    assert owner(disk / "searcher/file") == "root"
    assert owner(disk / "delayed_logs/other") == "root"
    assert owner(Path("/etc/passwd")) == "root"


def test_lost_and_found_is_ignored(disk):
    (disk / "lost+found").mkdir(mode=0o700)
    before = snapshot(disk / "lost+found")
    result = check(disk)
    assert result.returncode == 0, result.stderr
    assert snapshot(disk / "lost+found") == before


def test_unreadable_disk_fails(tmp_path):
    assert check(tmp_path / "missing").returncode != 0
    assert not (tmp_path / "missing").exists()


@pytest.fixture
def fake_mount(tmp_path):
    """A PATH where the disk is a mount point and `mount` only records its arguments."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "mount-calls"
    (bin_dir / "mountpoint").write_text("#!/bin/sh\nexit 0\n")
    (bin_dir / "mount").write_text(f'#!/bin/sh\necho "$*" >> {calls}\n')
    for stub in bin_dir.iterdir():
        stub.chmod(0o755)
    return {"PATH": f"{bin_dir}:{os.environ['PATH']}"}, calls


def test_mounted_disk_is_remounted_nodev_nosuid(disk, fake_mount):
    env, calls = fake_mount
    assert check(disk, **env).returncode == 0
    assert calls.read_text() == f"-o remount,nodev,nosuid {disk}\n"


def test_refused_disk_is_not_remounted(disk, fake_mount):
    env, calls = fake_mount
    (disk / "input").symlink_to("/etc")
    assert check(disk, **env).returncode == 1
    assert not calls.exists()


@pytest.mark.parametrize("before", [0o777, 0o2777])
def test_disk_root_is_reset_to_root_0755(disk, before):
    os.chown(disk, 1000, 1000)
    disk.chmod(before)
    result = check(disk)
    assert result.returncode == 0, result.stderr
    assert (disk.stat().st_uid, disk.stat().st_gid) == (0, 0)
    assert mode(disk) == 0o755
    assert (disk / "searcher").stat().st_gid == 1000


def test_refused_disk_keeps_its_root_owner_and_mode(disk):
    os.chown(disk, 1000, 1000)
    disk.chmod(0o777)
    (disk / "input").symlink_to("/etc")
    assert_refused(disk, "symlink", "input")
    assert (disk.stat().st_uid, disk.stat().st_gid, mode(disk)) == (1000, 1000, 0o777)
