#!/usr/bin/env bash
# Writes the GCP-only attestation policy for `attest measure portable`'s output.
#
# Verifiers read a record without image hashes as "any measurement", so this
# fails, and leaves no policy, unless every hash is there.
#
# Usage: scripts/portable_to_gcp_policy.sh portable_measurements.json measurements-gcp.json
set -euo pipefail

rm -f -- "$2"
trap 'rm -f -- "$2.part"' EXIT
jq '
  if .dcap | type == "object"
    and (keys - ["pe_sections"]) == ["cmdline_hash", "gpt_disk_guid_hash", "initrd_hash", "kernel_authenticode", "uki_authenticode"]
    and all(.[]; type == "string" and test("\\A[0-9a-f]{96}\\z"))
  then [{attestation_type: "gcp-tdx", dcap_image_hashes: .dcap}]
  else error("dcap does not have the expected image hashes") end
' "$1" >"$2.part"
[[ -s $2.part ]] || { echo "$1 is empty: no dcap image hashes" >&2; exit 1; }
mv -- "$2.part" "$2"
