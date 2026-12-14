#!/usr/bin/env bash

#
# catalog go and rust binaries with their SHA-256
#
# this runs after the other finalise scripts, so the hashes match the files in
# the image
#
set -euo pipefail

#
# - syft-json gives the packages to 95-gen-sbom.sh, but that import drops the
#   file digests
#
# - therefore, we also keep the cyclonedx file components (one per binary), with
#   the paths relative to the image root
#
# - syft gets the go module licenses from the module proxy (proxy.golang.org);
#   a module it can't fetch gets no license
#
SYFT_CHECK_FOR_APP_UPDATE=false \
SYFT_FILE_METADATA_SELECTION=owned-by-package \
SYFT_FILE_METADATA_DIGESTS=sha256 \
SYFT_GOLANG_SEARCH_REMOTE_LICENSES=true \
  syft -q scan "dir:${BUILDROOT:?}" --override-default-catalogers \
    go-module-binary-cataloger,cargo-auditable-binary-cataloger \
    -o syft-json="${OUTPUTDIR:?}/.sbom-root/usr/lib/sbom/binaries.syft.json" \
    -o cyclonedx-json="$OUTPUTDIR/.sbom-binaries.cdx.json"
jq --arg root "$BUILDROOT" '
    [.components[] | select(.type == "file") | .name |= ltrimstr($root)]' \
  "$OUTPUTDIR/.sbom-binaries.cdx.json" >"$OUTPUTDIR/.sbom-files.json"

# what syft found in each binary that nothing else there depends on (its main
# crate or module), purls by path, so that 95-gen-sbom.sh can put it under the
# binary
jq --arg root "$BUILDROOT" '
    ([.dependencies[]?.dependsOn[]? | {key: ., value: true}] | from_entries) as $deps
    | [.components[] | select(.type == "library" and .purl and ($deps[.["bom-ref"]] | not))
        | {purl, path: (.properties[]? | select(.name == "syft:location:0:path") | .value | ltrimstr($root))}]
    | group_by(.path) | map({key: .[0].path, value: map(.purl)}) | from_entries' \
  "$OUTPUTDIR/.sbom-binaries.cdx.json" >"$OUTPUTDIR/.sbom-binary-packages.json"
rm "$OUTPUTDIR/.sbom-binaries.cdx.json"

# the path of each go binary by its main module (purl without version), for its
# license (95-gen-sbom.sh)
jq '[.artifacts[] | select(.metadata.mainModule? == .name)
    | {key: (.purl | sub("[@?#].*$"; "")), value: .locations[0].path}] | from_entries' \
  "$OUTPUTDIR/.sbom-root/usr/lib/sbom/binaries.syft.json" >"$OUTPUTDIR/.sbom-main-modules.json"
