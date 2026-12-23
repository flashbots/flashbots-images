"""vault_fetch (observability/vault.sh) with a fake metadata server and Vault."""

import json
import os
import subprocess
from pathlib import Path

import pytest

VAULT_SH = (
    Path(__file__).parents[2]
    / "modules/flashbox/observability/mkosi.extra/usr/lib/flashbox/vault.sh"
)

# Answers each URL with the file named after its last path segment.
FAKE_CURL = """#!/bin/bash
url=${!#}
echo "$url" >> "$FAKE/calls"
cat "$FAKE/${url##*/}"
"""

# The way flashbox-observability-setup sources and calls it.
CALLER = """
set -eu -o pipefail
. "$1"
if ! vault_fetch; then
    echo refused
    exit 0
fi
env -0 | grep -z '^METRICS_FLASHBOTS_'
"""

VALUES = {
    "METRICS_FLASHBOTS_WORKSPACE": "ws-01234567-89ab-cdef-0123-456789abcdef",
    "METRICS_FLASHBOTS_REGION": "us-east-2",
    "METRICS_FLASHBOTS_ACCESS_KEY": "AKIAIOSFODNN7EXAMPLE",
    "METRICS_FLASHBOTS_SECRET_KEY": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
}
ADDR = "https://vault.example.com:8200"


@pytest.fixture
def fetch(tmp_path):
    curl = tmp_path / "curl"
    curl.write_text(FAKE_CURL)
    curl.chmod(0o755)

    def run(addr=ADDR, **overrides):
        files = {
            "vault_addr": addr,
            "vault_auth_mount_gcp": "auth/gcp",
            "vault_role": "role",
            "vault_kv_path": "kv/data",
            "vault_kv_common_suffix": "common",
            "identity": "jwt",
            "login": json.dumps({"auth": {"client_token": "token"}}),
            "common": json.dumps({"data": {"data": {**VALUES, **overrides}}}),
        }
        for name, content in files.items():
            (tmp_path / name).write_text(content)
        return subprocess.run(
            ["bash", "-c", CALLER, "caller", str(VAULT_SH)],
            env={"PATH": f"{tmp_path}:{os.environ['PATH']}", "FAKE": str(tmp_path)},
            capture_output=True,
            text=True,
        )

    run.calls = lambda: (tmp_path / "calls").read_text().splitlines()
    return run


def exported(result):
    assert result.returncode == 0, result.stderr
    return dict(e.split("=", 1) for e in result.stdout.split("\0") if e)


def assert_refused(result, message):
    assert result.returncode == 0, result.stderr
    assert result.stdout == "refused\n"
    # The message alone: a refused value is not printed.
    assert result.stderr == f"vault_fetch: {message}\n"


def test_valid_values_are_exported(fetch):
    assert exported(fetch()) == VALUES


# Command substitution drops trailing newlines before the check, so these reach
# it, and the config, as one line.
@pytest.mark.parametrize("name", VALUES)
def test_trailing_newlines_are_dropped(fetch, name):
    assert exported(fetch(**{name: VALUES[name] + "\n\n"})) == VALUES


@pytest.mark.parametrize("template", ["extra\n{}", "\n{}", "{}\nextra", "{}\n\nextra"])
@pytest.mark.parametrize(
    "name, message",
    [
        ("METRICS_FLASHBOTS_WORKSPACE", "WORKSPACE is not an AMP workspace id"),
        ("METRICS_FLASHBOTS_REGION", "REGION is not an AWS region"),
        ("METRICS_FLASHBOTS_ACCESS_KEY", "ACCESS_KEY is not an AWS access key id"),
        ("METRICS_FLASHBOTS_SECRET_KEY", "SECRET_KEY is not an AWS secret key"),
    ],
)
def test_value_with_another_line_is_refused(fetch, name, message, template):
    assert_refused(fetch(**{name: template.format(VALUES[name])}), message)


@pytest.mark.parametrize(
    "addr",
    [
        ADDR,
        ADDR + "\n",
        "http://10.0.0.1",
        "http://vault",
        "https://vault_a.internal.:443",
        "https://[fd00::1]:8200",
    ],
)
def test_vault_addr_is_accepted(fetch, addr):
    assert exported(fetch(addr=addr)) == VALUES


@pytest.mark.parametrize(
    "addr",
    [
        "",
        "vault.example.com",
        "ftp://vault.example.com",
        "https://",
        "https://vault.example.com/",
        "https://vault.example.com/path",
        "https://vault.example.com:port",
        "https://vault example.com",
        "extra\n" + ADDR,
        "\n" + ADDR,
        ADDR + "\nextra",
    ],
)
def test_vault_addr_is_refused(fetch, addr):
    assert_refused(fetch(addr=addr), "vault_addr is not an http(s)://host[:port] URL")
    # Refused before the identity token is fetched or anything is sent to it.
    assert not any(u.endswith(("/identity", "/login")) for u in fetch.calls())
