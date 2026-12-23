"""`make measure-portable-gcp`, and the check that the readme gives to builders."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
README = REPO / "modules/flashbox/flashbox-jit/readme.md"
NAMES = [
    "uki_authenticode", "kernel_authenticode", "cmdline_hash", "initrd_hash", "gpt_disk_guid_hash",
]  # fmt: skip
HASHES = {name: f"{i:x}" * 96 for i, name in enumerate(NAMES, 1)}
RECENT = {**HASHES, "pe_sections": "ab" * 48}

BAD = {
    "missing": None,
    "empty": {},
    "text": "ab" * 48,
    "list": list(HASHES.values()),
    "short-hash": {**HASHES, "initrd_hash": "4" * 95},
    "long-hash": {**HASHES, "initrd_hash": "4" * 98},
    "newline": {**HASHES, "initrd_hash": "4" * 96 + "\n"},
    "not-hex": {**HASHES, "initrd_hash": "g" * 96},
    "null-hash": {**HASHES, "initrd_hash": None},
    "missing-hash": {k: v for k, v in HASHES.items() if k != "initrd_hash"},
    "unknown-name": {**HASHES, "other": "4" * 96},
    "short-pe-sections": {**HASHES, "pe_sections": "ab"},
}


@pytest.fixture
def checkout(tmp_path):
    """The Makefile and its scripts, with an `attest` that prints attest.json."""
    shutil.copy(REPO / "Makefile", tmp_path)
    shutil.copytree(REPO / "scripts", tmp_path / "scripts")
    (tmp_path / ".bypass-lima").touch()
    (tmp_path / "build").mkdir()
    (tmp_path / "bin").mkdir()
    attest = tmp_path / "bin/attest"
    attest.write_text(f'#!/bin/sh\ncat "{tmp_path}/attest.json"\n')
    attest.chmod(0o755)
    return tmp_path


def make(checkout, output):
    (checkout / "attest.json").write_text(json.dumps(output))
    env = {**os.environ, "PATH": f"{checkout}/bin:{os.environ['PATH']}", "IN_NIX_SHELL": "1"}
    return subprocess.run(
        ["make", "measure-portable-gcp"], cwd=checkout, env=env, capture_output=True, text=True
    )


@pytest.mark.parametrize("hashes", [HASHES, RECENT], ids=["five", "with-pe-sections"])
def test_policy_has_the_image_hashes(checkout, hashes):
    result = make(checkout, {"kind": "portable", "azure": None, "dcap": hashes})
    assert result.returncode == 0, result.stderr
    policy = [{"attestation_type": "gcp-tdx", "dcap_image_hashes": hashes}]
    written = (checkout / "build/measurements-gcp.json").read_text()
    assert written == json.dumps(policy, indent=2) + "\n"
    assert [p.name for p in (checkout / "build").iterdir() if "gcp" in p.name] == [
        "measurements-gcp.json"
    ]


@pytest.mark.parametrize("name", BAD)
def test_no_policy_without_the_hashes(checkout, name):
    (checkout / "build/measurements-gcp.json").write_text("from an earlier build\n")
    output = {"kind": "portable", "azure": None}
    if name != "missing":
        output["dcap"] = BAD[name]
    result = make(checkout, output)
    assert result.returncode != 0
    assert "dcap" in result.stderr
    assert [p.name for p in (checkout / "build").iterdir()] == ["portable_measurements.json"]


def test_no_old_policy_when_attest_fails(checkout):
    (checkout / "build/measurements-gcp.json").write_text("from an earlier build\n")
    (checkout / "bin/attest").write_text("#!/bin/sh\nexit 1\n")
    assert make(checkout, {}).returncode != 0
    assert not (checkout / "build/measurements-gcp.json").exists()


# The builder's check


def builders_check(tmp_path, text):
    commands = re.findall(r"^ *```bash\n(.*?)^ *```$", README.read_text(), re.M | re.S)
    (command,) = [c for c in commands if "jq" in c and "measurements-gcp.json" in c]
    (tmp_path / "measurements-gcp.json").write_text(text)
    return subprocess.run(["bash", "-c", command], cwd=tmp_path, capture_output=True, text=True)


def record(hashes, **other):
    return {"attestation_type": "gcp-tdx", "dcap_image_hashes": hashes, **other}


@pytest.mark.parametrize("records", [[record(HASHES)], [record(HASHES), record(RECENT)]])
def test_builders_check_accepts_real_policies(tmp_path, records):
    result = builders_check(tmp_path, json.dumps(records))
    assert (result.returncode, result.stdout) == (0, "ok\n"), result.stderr


REFUSED = {
    "no-text": "",
    "null": "null",
    "no-records": "[]",
    "object": "{}",
    "type-only": json.dumps([{"attestation_type": "gcp-tdx"}]),
    "other-type": json.dumps([{"attestation_type": "dcap-tdx", "dcap_image_hashes": HASHES}]),
    "registers": json.dumps([{"attestation_type": "gcp-tdx", "measurements": {}}]),
    "second-type": json.dumps([record(HASHES), {"attestation_type": "none"}]),
    **{f"hashes-{k}": json.dumps([record(HASHES), record(v)]) for k, v in BAD.items()},
}


@pytest.mark.parametrize("name", REFUSED)
def test_builders_check_refuses_everything_else(tmp_path, name):
    result = builders_check(tmp_path, REFUSED[name])
    assert result.returncode != 0
    assert "ok" not in result.stdout
