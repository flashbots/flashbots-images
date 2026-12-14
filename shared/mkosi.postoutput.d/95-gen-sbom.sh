#!/usr/bin/env bash
set -euo pipefail

root="$OUTPUTDIR/.sbom-root"
out="$OUTPUTDIR/${IMAGE_ID}_${IMAGE_VERSION}"

# Bind the SBOM to the primary image artifact.  The profiles' post-output
# scripts (mkosi.profiles/*/mkosi.postoutput) run after this one: they must not
# change it, or the hash here won't match the published file
image="$out.efi"
[[ -f "$out.raw" ]] && image="$out.raw"
sha=$(sha256sum "$image" | cut -d' ' -f1)

export SYFT_CHECK_FOR_APP_UPDATE=false
export SYFT_FILE_METADATA_SELECTION=none
syft scan "dir:$root" \
  --select-catalogers +sbom-cataloger \
  --source-name "$IMAGE_ID" \
  --source-version "$IMAGE_VERSION" \
  -o cyclonedx-json |
  jq --arg file "${image##*/}" --arg sha "$sha" \
    --rawfile debs "$OUTPUTDIR/.sbom-debs.tsv" \
    --slurpfile files "$OUTPUTDIR/.sbom-files.json" \
    --slurpfile licenses "$OUTPUTDIR/.sbom-licenses.json" \
    --slurpfile mains "$OUTPUTDIR/.sbom-main-modules.json" \
    --slurpfile owners "$OUTPUTDIR/.sbom-owners.json" \
    --slurpfile binpkgs "$OUTPUTDIR/.sbom-binary-packages.json" \
    --rawfile dpkgfiles "$OUTPUTDIR/.sbom-dpkg-files.tsv" '
    # actions/attest requires serialNumber; derive a UUIDv8 from the image hash to stay reproducible
    def hexval: . as $c | "0123456789abcdef" | index($c);
    # purls percent-encode some characters ("+" is %2B), the license keys do not
    def unescape: gsub("%(?<h>[0-9A-Fa-f]{2})"; .h | ascii_downcase | [(.[0:1] | hexval) * 16 + (.[1:2] | hexval)] | implode);
    # .deb SHA-256 and URL by "package version arch", from 95-prepare-sbom.sh
    ($debs | split("\n") | map(select(. != "") | split("\t")
      | {key: "\(.[0]) \(.[1]) \(.[2])", value: {sha256: .[3], url: .[4]}}) | from_entries) as $deb
    | .serialNumber = "urn:uuid:\($sha[0:8])-\($sha[8:12])-8\($sha[13:16])-\(["8","9","a","b"][($sha[16:17] | hexval) % 4])\($sha[17:20])-\($sha[20:32])"
    | del(.components[].properties[]? | select(.name == "syft:cpe23"))
    | .components[] |= (
        if (.purl // "" | startswith("pkg:deb/")) then
          (.purl | capture("[?&]arch=(?<arch>[^&#]+)") // {arch: ""}).arch as $arch
          | ($deb["\(.name) \(.version) \($arch)"]
              // error("no .deb SHA-256 for \(.purl)")) as $d
          | .hashes = [{alg: "SHA-256", content: $d.sha256}]
          | if $d.url != "" then .externalReferences += [{type: "distribution", url: $d.url}] end
        end)
    # Binaries with their SHA-256, from 95-prepare-sbom-binaries.sh
    | .components += $files[0]
    # Licenses only: from a go module syft also takes the NOTICE files and any
    # file named license* (license_test.go, scripts/license.sh), by its .url.
    # shortcut: source files by their extension, add one if it shows up
    | .components[].licenses |= (. // [] | map(select(.license.url // "" | sub("^.*/"; "")
        | test("^notice|\\.(go|sh|bats|ya?ml|json|py|js|ts|rs|c|h)$"; "i") | not)))
    # Every component gets a license.  Where syft found none: from the build
    # (95-prepare-sbom.sh) by purl without qualifiers, by purl without version,
    # or by path (files, and the main modules of go binaries); a binary from a
    # Debian package gets the package license; else "unknown"
    | ([.components[] | select((.purl // "" | startswith("pkg:deb/")) and (.licenses // []) != [])
        | {key: .name, value: .licenses}] | from_entries) as $deblicenses
    | ($dpkgfiles | split("\n") | map(select(. != "") | split("\t") | {key: .[0], value: .[1]})
        | from_entries) as $dpkgowner
    | .components[] |= (
        if (.licenses // []) == [] then
          ((.purl // "") | sub("[?#].*$"; "") | unescape) as $purl
          | (if .type == "file" then .name else $mains[0][$purl | sub("@.*$"; "")] end // "") as $path
          | ($licenses[0][$purl] // $licenses[0][$purl | sub("@.*$"; "")] // $licenses[0][$path]) as $license
          | .licenses = if $license then [{expression: $license}]
              else $deblicenses[$dpkgowner[$path] // ""] // [{license: {name: "unknown"}}] end
        end)
    # Packages above their binaries, so that each is at the top of the dependency
    # tree once: the package that installed a binary (from the build scripts, or
    # a Debian package) depends on it, and the binary on what syft found in it
    # that nothing else there depends on (its main crate or module).  The source
    # of a .deb the build scripts made (the kernel) depends on the .deb.
    # shortcut: two binaries with the same main module (as ops-agent) get both
    | (reduce (.components[] | select(.purl) | [(.purl | sub("[?#].*$"; "") | unescape), .["bom-ref"]]) as [$k, $r]
        ({}; .[$k] += [$r])) as $bypurl
    | ([.components[] | select(.purl // "" | startswith("pkg:deb/")) | {key: .name, value: .["bom-ref"]}]
        | from_entries) as $debref
    | .dependencies += [.components[] | select(.type == "file") | .name as $path | .["bom-ref"] as $file
        | ($bypurl[$owners[0][$path] // ""][0] // $debref[$dpkgowner[$path] // ""]) as $owner
        | (if $owner then {ref: $owner, dependsOn: [$file]} else empty end),
          {ref: $file, dependsOn: [$binpkgs[0][$path][]? | sub("[?#].*$"; "") | unescape | $bypurl[.][]?]}]
    | .dependencies += [$owners[0] | to_entries[] | select(.key | startswith("pkg:"))
        | {ref: $bypurl[.value][0], dependsOn: ($bypurl[.key] // [])} | select(.ref)]
    | .dependencies |= (group_by(.ref) | map({ref: .[0].ref, dependsOn: ([.[].dependsOn[]?] | unique)}))
    | .metadata.timestamp = "1970-01-01T00:00:00Z"
    | .metadata.component += {
        "bom-ref": "root", "type": "operating-system",
        hashes: [{alg: "SHA-256", content: $sha}],
        properties: [{name: "sbom:image-file", value: $file}]}' \
    >"$out.sbom.cdx.json"

rm -r "$root" "$OUTPUTDIR"/.sbom-{debs.tsv,files.json,licenses.json,main-modules.json,dpkg-files.tsv,owners.json,binary-packages.json}
