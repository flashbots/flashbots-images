import ctypes
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
from test_watch import JIT

CHECK = JIT / "check-config.sh"
SHIPPED = JIT / "mkosi.extra/etc/jit-router"
LOCATIONS = ["staging-us", "us", "eu", "ap"]
ZEROS = "0" * 64
KEY = "ab" * 32
LEG_GAS = '{"VENUE_A":133000,"VENUE_B":0}'
COMMON = f"""\
# A comment; with "quotes" and $signs

JIT_ATTESTED_TLS=true
JIT_BUILDER_KEYS=builder-1={KEY}
ETH_RPC_URL=http://127.0.0.1:8545
HTTP_ADDR=127.0.0.1:8081
JIT_ATTESTATION_SOCKET=/run/attestation-provider/attestation.sock
JIT_DECISION_LOG=/run/jit-router-log/bob.log
JIT_ROUTE_CONCURRENCY=4
JIT_LEG_GAS={LEG_GAS}
"""


def write_valid(etc):
    (etc / "settings").mkdir(parents=True)
    (etc / "pins").write_text(f"{KEY}  jit-router\n")
    (etc / "settings/common.env").write_text(COMMON)
    for location in LOCATIONS:
        (etc / f"settings/{location}.env").write_text(
            f"JIT_BOX_NAME={location}\nPAMM_QUOTE_STREAM_URL=ws://192.0.2.1:8645/feed?mode=merged"
        )


@pytest.fixture
def etc(tmp_path):
    write_valid(tmp_path / "etc")
    return tmp_path / "etc"


def check(etc):
    return subprocess.run([CHECK, etc], capture_output=True, text=True, timeout=60)


def add(etc, text, name="common"):
    with open(etc / f"settings/{name}.env", "ab") as f:
        f.write(b"\n" + (text if isinstance(text, bytes) else text.encode()) + b"\n")


def replace(etc, old, new):
    path = etc / "settings/common.env"
    assert old in path.read_text()
    path.write_text(path.read_text().replace(old, new))


def assert_refused(etc, *words):
    result = check(etc)
    assert result.returncode == 1, result.stderr
    for word in words:
        assert word in result.stderr


def assert_passes(etc):
    result = check(etc)
    assert result.returncode == 0, result.stderr
    return result


def as_prepare_joins(etc, location):
    files = [etc / "settings/common.env", etc / f"settings/{location}.env"]
    return b"".join(f.read_bytes() + b"\n" for f in files)


def systemd_reads(path):
    """Parses the file with the function that systemd uses for EnvironmentFile=."""
    [library] = Path("/usr/lib").glob("*/systemd/libsystemd-shared-*.so")
    lines = ctypes.POINTER(ctypes.c_char_p)()
    load = ctypes.CDLL(str(library)).load_env_file
    assert load(None, os.fsencode(path), ctypes.byref(lines)) == 0
    result = {}
    for line in lines:
        if line is None:
            return result
        name, value = line.decode().split("=", 1)
        result[name] = value


def plain(content):
    lines = [x for x in content.decode().split("\n") if x and not x.startswith("#")]
    return dict(line.split("=", 1) for line in lines)


@pytest.mark.skipif(not os.path.lexists(SHIPPED), reason="the settings are not in this checkout")
def test_shipped_files_pass(tmp_path):
    assert_passes(SHIPPED)
    for location in LOCATIONS:
        content = as_prepare_joins(SHIPPED, location)
        (tmp_path / "env").write_bytes(content)
        assert systemd_reads(tmp_path / "env") == plain(content)


def test_valid_files_pass_without_a_notice(etc):
    assert "notice" not in assert_passes(etc).stderr


def test_systemd_reads_accepted_files_as_plain_strings(etc, tmp_path):
    (tmp_path / "env").write_bytes(as_prepare_joins(etc, "us"))
    read = systemd_reads(tmp_path / "env")
    assert read == plain((tmp_path / "env").read_bytes())
    assert read["JIT_LEG_GAS"] == LEG_GAS
    assert read["JIT_BOX_NAME"] == "us"


@pytest.mark.parametrize(
    "line, read",
    [
        ("JIT_X='a'", "a"),
        ('JIT_X="a"b', "ab"),
        ("JIT_X=a\\nb", "anb"),
        ("JIT_X=a ", "a"),
        ("JIT_X=a\rJIT_X=c", "c"),
    ],
)
def test_systemd_reads_refused_values_differently(etc, tmp_path, line, read):
    (tmp_path / "env").write_bytes(line.encode() + b"\n")
    assert systemd_reads(tmp_path / "env") == {"JIT_X": read}
    add(etc, line)
    assert_refused(etc, "common")


def test_image_build_runs_the_check():
    lines = (JIT / "mkosi.postinst").read_text().splitlines()
    path = CHECK.relative_to(JIT.parents[2])
    assert f'"$SRCDIR/{path}" "$BUILDROOT/etc/jit-router"' in lines
    assert os.stat(CHECK).st_mode & stat.S_IXUSR


def test_shellcheck():
    subprocess.run(["shellcheck", CHECK, JIT / "mkosi.postinst"], check=True)


# Fixed values

FIXED = {
    "JIT_ATTESTED_TLS": "true",
    "JIT_ATTESTATION_SOCKET": "/run/attestation-provider/attestation.sock",
    "JIT_DECISION_LOG": "/run/jit-router-log/bob.log",
    "ETH_RPC_URL": "http://127.0.0.1:8545",
    "HTTP_ADDR": "127.0.0.1:8081",
}


@pytest.mark.parametrize("name", FIXED)
def test_absent_value_fails_unless_every_location_sets_it(etc, name):
    line = f"{name}={FIXED[name]}"
    replace(etc, f"{line}\n", "")
    for location in LOCATIONS:
        assert_refused(etc, location, name)
        add(etc, line, location)
    assert_passes(etc)


@pytest.mark.parametrize("location", LOCATIONS)
@pytest.mark.parametrize(
    "name, value",
    [(name, "") for name in FIXED]
    + [
        ("JIT_ATTESTED_TLS", "false"),
        ("JIT_ATTESTED_TLS", "TRUE"),
        ("JIT_ATTESTED_TLS", "1"),
        ("JIT_ATTESTATION_SOCKET", "/tmp/x"),
        ("JIT_DECISION_LOG", "/run/jit-router-log/other"),
        ("ETH_RPC_URL", "http://203.0.113.9:8645"),
        ("ETH_RPC_URL", "http://127.0.0.1:8545/"),
        ("HTTP_ADDR", "0.0.0.0:8081"),
        ("HTTP_ADDR", "127.0.0.1:8082"),
        ("GRPC_ADDR", ""),
        ("GRPC_ADDR", "0.0.0.0:9000"),
        ("GRPC_ADDR", "127.0.0.1:50051"),
    ],
)
def test_location_cannot_change_a_fixed_value(etc, location, name, value):
    add(etc, f"{name}={value}", location)
    assert_refused(etc, f"{location}: {name}")


def test_route_port_may_be_stated(etc):
    add(etc, "GRPC_ADDR=0.0.0.0:50051")
    assert_passes(etc)


# Names


@pytest.mark.parametrize("where", ["common", "ap"])
@pytest.mark.parametrize(
    "key",
    [
        "JIT_ADMIN_TOKEN",
        "JIT_ADMIN_PUBLIC",
        "JIT_CH_URL",
        "JIT_CH_PASSWORD",
        "JIT_CAPTURE_DIR",
        "JIT_ROUTER_SERVICE_ADDR",
        "JIT_STATE_DIFF_PRICING",
        "EXAMPLE_API_KEY",
        "OTEL_EXPORTER_OTLP_ENDPOINT",
    ],
)
def test_forbidden_settings_fail(etc, key, where):
    add(etc, f"{key}=1", where)
    assert_refused(etc, where, key)


CREDENTIALS = "KEY KEYS TOKEN TOKENS SECRET SECRETS PASSWORD PASS CREDENTIAL CREDENTIALS".split()
VISIBLE = "settings are measured and visible, so they can't hold a secret"


@pytest.mark.parametrize("where", ["common", "ap"])
@pytest.mark.parametrize("word", CREDENTIALS)
@pytest.mark.parametrize("key", ["JIT_{}", "JIT_X_{}", "JIT_{}_X", "JIT_X_{}_Y"])
def test_name_like_a_credential_fails(etc, key, word, where):
    add(etc, f"{key.format(word)}=1", where)
    assert_refused(etc, where, key.format(word), VISIBLE)


@pytest.mark.parametrize("key", ["JIT_BUILDER_KEY", "JIT_BUILDER_KEYS_X", "JIT_X_BUILDER_KEYS"])
def test_only_the_exact_name_of_the_builder_keys_may_have_keys(etc, key):
    add(etc, f"{key}=builder-1={KEY}")
    assert_refused(etc, key, VISIBLE)


@pytest.mark.parametrize("key", ["JIT_KEYED", "JIT_MONKEY", "JIT_PASSES_X", "JIT_BYPASS", "JIT_TOKENIZE"])
def test_a_longer_word_is_not_a_credential(etc, key):
    add(etc, f"{key}=1")
    assert_passes(etc)


@pytest.mark.parametrize(
    "value",
    [
        "ws://192.0.2.1/feed?key=hunter2",
        "ws://192.0.2.1/feed?mode=merged&api_key=hunter2",
        "ws://192.0.2.1/feed?Access-Token=hunter2",
        "ws://192.0.2.1/feed?SECRET=hunter2&mode=merged",
        "ws://192.0.2.1/feed?x.pass.y=hunter2",
        "ws://192.0.2.1/feed?mode=merged&password",
        "192.0.2.1?credentials=hunter2",
    ],
)
def test_query_parameter_like_a_credential_fails(etc, value):
    add(etc, f"JIT_X={value}", "eu")
    assert_refused(etc, "eu.env", "JIT_X", VISIBLE)
    assert "hunter2" not in check(etc).stderr


@pytest.mark.parametrize("user", ["user", "user:hunter2", ":hunter2"])
def test_url_with_user_info_fails(etc, user):
    add(etc, f"JIT_X=ws://{user}@192.0.2.1/feed", "eu")
    assert_refused(etc, "eu.env", "JIT_X")
    assert "hunter2" not in check(etc).stderr


@pytest.mark.parametrize("query", ["mode=token", "monkey=1", "mode=merged&passes=2", ""])
def test_other_query_parameters_pass(etc, query):
    add(etc, f"JIT_X=ws://192.0.2.1/key/feed?{query}")
    assert_passes(etc)


@pytest.mark.parametrize("key", ["JIT_BOX_LOCATION", "JIT_OPERATOR_PAUSED", "JIT_OPERATOR_KEY_SHA256"])
def test_operator_values_cannot_be_preset(etc, key):
    add(etc, f"{key}=", "us")
    assert_refused(etc, "us", key)


@pytest.mark.parametrize(
    "key",
    "PATH PERSISTENT ETC_DIR RUN_DIR STATE_FILE LOCK_FILE KEY_FILE UPLOADS MAX_BINARY LD_PRELOAD"
    " BASH_ENV BASH_FUNC_say%% ENV IFS SHELLOPTS BASHOPTS PS4 LC_ALL TMPDIR POSIXLY_CORRECT"
    " HOME RUST_LOG http_proxy jit_example JIT_a".split(),
)
def test_names_that_prepare_or_the_shell_could_use_fail(etc, key):
    add(etc, f"{key}=1")
    assert_refused(etc, "common")


def test_prepare_reads_no_allowed_name():
    scripts = [JIT / "mkosi.extra/usr/lib/jit-router" / n for n in ["prepare", "operator-files"]]
    used = set(re.findall(r"\$\{?([A-Za-z_]\w*)", "".join(s.read_text() for s in scripts)))
    allowed = {"ETH_RPC_URL", "GRPC_ADDR", "HTTP_ADDR", "PAMM_QUOTE_STREAM_URL"}
    assert "PERSISTENT" in used
    assert not {name for name in used if name in allowed or name.startswith("JIT_")}


def test_same_name_twice_in_a_file_fails(etc):
    add(etc, "HTTP_ADDR=127.0.0.1:8081")
    assert_refused(etc, "common", "HTTP_ADDR")


def test_location_may_override_a_common_value(etc):
    add(etc, "JIT_ROUTE_CONCURRENCY=8", "us")
    assert_passes(etc)


# Lines and values


@pytest.mark.parametrize(
    "line",
    [
        "JIT_X='a'",
        'JIT_X="a"',
        'JIT_X=a"b"',
        "JIT_X=a\\",
        "JIT_X=a\\nb",
        "JIT_X=$HOME",
        "JIT_X=a b",
        "JIT_X=a ",
        "JIT_X= a",
        "JIT_X=a\t",
        "JIT_X=a#b",
        'JIT_X={"A":1',
        'JIT_X={"A":"b"}',
        'JIT_X={"A": 1}',
        'JIT_X={"A":1}}',
        "JIT_X=a\rJIT_ATTESTED_TLS=false",
        "# comment\rJIT_ATTESTED_TLS=false",
        "# comment \\",
        "JIT_X=caf\u00e9",
        b"JIT_X=a\0b",
        "JIT_X",
        "JIT_X =a",
        " JIT_X=a",
        " # comment",
        "; comment",
        "export JIT_X=a",
        "=a",
        " ",
    ],
)
def test_lines_that_are_not_plain_fail(etc, line):
    add(etc, line, "eu")
    assert_refused(etc, "eu")


def test_messages_do_not_repeat_values(etc):
    add(etc, "JIT_ADMIN_TOKEN=hunter2")
    add(etc, "JIT_X='hunter2'")
    result = check(etc)
    assert result.returncode == 1
    assert "hunter2" not in result.stdout + result.stderr


# Builders


@pytest.mark.parametrize(
    "value",
    [
        "",
        f"acme={KEY}",
        f"builder-={KEY}",
        f"builder-1a={KEY}",
        f"builder-1={KEY},acme={KEY}",
        f"builder-1={KEY[:-1]}",
        f"builder-1={KEY}0",
        f"builder-1={KEY.upper()}",
        f"builder-1={KEY},",
        KEY,
    ],
)
def test_builder_ids_are_neutral(etc, value):
    add(etc, f"JIT_BUILDER_KEYS={value}", "us")
    assert_refused(etc, "us", "JIT_BUILDER_KEYS")


def test_builder_keys_are_required(etc):
    replace(etc, f"JIT_BUILDER_KEYS=builder-1={KEY}\n", "")
    assert_refused(etc, "JIT_BUILDER_KEYS")


def test_several_builders_pass(etc):
    add(etc, f"JIT_BUILDER_KEYS=builder-1={KEY},builder-1={'cd' * 32},builder-12={'ef' * 32}", "us")
    assert_passes(etc)


def builder_list(*builders):
    return "JIT_BUILDER_KEYS=" + ",".join(f"{name}={key:064x}" for name, key in builders)


# The router doesn't start with any of the refused lists.


def test_at_most_four_builder_ids(etc):
    four = [(f"builder-{n}", n) for n in range(1, 5)]
    add(etc, builder_list(*four, ("builder-1", 5)), "us")
    assert_passes(etc)
    add(etc, builder_list(*four, ("builder-5", 5)), "ap")
    assert_refused(etc, "ap: JIT_BUILDER_KEYS", "4")


def test_one_key_under_two_builder_ids_fails(etc):
    add(etc, builder_list(("builder-1", 7), ("builder-2", 8), ("builder-1", 7)), "us")
    assert_passes(etc)
    add(etc, builder_list(("builder-1", 7), ("builder-2", 8), ("builder-3", 7)), "eu")
    assert_refused(etc, "eu: JIT_BUILDER_KEYS", "same key")


def test_builder_id_has_at_most_32_characters(etc):
    add(etc, builder_list(("builder-" + "1" * 24, 1)), "us")
    assert_passes(etc)
    add(etc, builder_list(("builder-" + "1" * 25, 1)), "eu")
    assert_refused(etc, "eu: JIT_BUILDER_KEYS", "32")


def test_messages_do_not_repeat_builder_keys(etc):
    add(etc, f"JIT_BUILDER_KEYS=builder-1={KEY},builder-2={KEY}", "us")
    result = check(etc)
    assert result.returncode == 1
    assert KEY not in result.stdout + result.stderr


# Box names


@pytest.mark.parametrize("location", LOCATIONS)
def test_every_location_needs_a_box_name(etc, location):
    path = etc / f"settings/{location}.env"
    path.write_text(path.read_text().replace(f"JIT_BOX_NAME={location}\n", ""))
    assert_refused(etc, f"{location}: JIT_BOX_NAME")


@pytest.mark.parametrize("name", ["", "Box", "a_b", "a.b", "a" * 33])
def test_box_name_that_the_router_refuses_fails(etc, name):
    path = etc / "settings/us.env"
    path.write_text(f"JIT_BOX_NAME={name}\n")
    assert_refused(etc, "us: JIT_BOX_NAME")


def test_longest_box_name_passes(etc):
    (etc / "settings/us.env").write_text(f"JIT_BOX_NAME={'a' * 32}\n")
    assert_passes(etc)


def test_placeholder_builder_passes_with_a_notice(etc):
    add(etc, f"JIT_BUILDER_KEYS=builder-1={ZEROS}", "ap")
    stderr = assert_passes(etc).stderr
    assert "notice" in stderr and "ap" in stderr and "JIT_BUILDER_KEYS" in stderr


# Files


@pytest.mark.parametrize(
    "pins",
    [
        "",
        f"{KEY}  other\n",
        f"{KEY}  jit-router\n{KEY}  jit-router\n",
        f"{KEY} jit-router\n",
        f"{KEY[:-1]}  jit-router\n",
        f"{KEY}0  jit-router\n",
        f"{KEY.upper()}  jit-router\n",
        f"{KEY}  jit-router\n\n",
        f"# comment\n{KEY}  jit-router\n",
        f"{KEY}  jit-router\n{KEY}  ../x\n",
        f"{KEY}  jit-router\r\n",
        f"{KEY}  jit-router\0\n",
    ],
)
def test_pins_need_one_jit_router_line_of_64_hex(etc, pins):
    (etc / "pins").write_text(pins)
    assert_refused(etc, "pins")


def test_pins_may_list_more_files(etc):
    (etc / "pins").write_text(f"{KEY}  universe.json\n{KEY}  jit-router")
    assert "notice" not in assert_passes(etc).stderr


def test_placeholder_pin_passes_with_a_notice(etc):
    (etc / "pins").write_text(f"{ZEROS}  jit-router\n")
    stderr = assert_passes(etc).stderr
    assert "notice" in stderr and "pins" in stderr


def assert_one_line(etc, *words):
    result = check(etc)
    assert result.returncode == 1
    assert len(result.stderr.splitlines()) == 1, result.stderr
    for word in words:
        assert word in result.stderr


@pytest.mark.parametrize("name", ["pins", "settings/common.env", "settings/ap.env"])
def test_missing_file_fails_with_one_line(etc, name):
    (etc / name).unlink()
    assert_one_line(etc, "missing", name)


def test_missing_directory_fails_with_one_line(etc):
    shutil.rmtree(etc / "settings")
    assert_one_line(etc, "missing", "settings/common.env", "settings/us.env")
    shutil.rmtree(etc)
    assert_one_line(etc, "missing", "pins", "settings/common.env")


@pytest.mark.parametrize("name", ["asia.env", "us.env.bak", ".us.env.swp", "sub"])
def test_unexpected_entry_in_settings_fails(etc, name):
    path = etc / "settings" / name
    path.mkdir() if name == "sub" else path.write_text("")
    assert_refused(etc, f"settings/{name}")


@pytest.mark.parametrize("name", ["", "pins", "settings", "settings/common.env", "settings/eu.env"])
def test_symlink_fails(etc, tmp_path, name):
    (etc / name).rename(tmp_path / "real")
    (etc / name).symlink_to(tmp_path / "real")
    assert_refused(etc, "symlink")


def test_dangling_symlink_fails(etc):
    (etc / "settings/us.env").unlink()
    (etc / "settings/us.env").symlink_to("nowhere")
    assert_refused(etc, "settings/us.env", "symlink")
