#!/usr/bin/env bash

build_rust_package() {
    local package="$1"
    local version="$2"
    local git_url="$3"
    local provided_binary="${4:-}"
    local extra_features="${5:-}"
    local extra_rustflags="${6:-}"
    local cargo_package="${7:-$package}"

    local dest_path="$DESTDIR/usr/bin/$package"
    mkdir -p "$DESTDIR/usr/bin"

    # If binary path is provided, use it directly
    if [ -n "$provided_binary" ]; then
        echo "Using provided binary for $package"
        cp "$provided_binary" "$dest_path"
        return
    fi

    # Clone the repository
    local build_dir="$BUILDROOT/build/$package"
    local source_url=$git_url
    mkdir -p "$build_dir"
    set +x # don't leak github token into logs
    echo "Cloning ${git_url}"
    if [ -f "$BUILDDIR/.ghtoken" ]; then
        git_url="${git_url/#https:\/\/github.com/https:\/\/x-access-token:$(cat "$BUILDDIR/.ghtoken")@github.com}"
    fi
    git clone --depth 1 --branch "$version" "$git_url" "$build_dir" || (
        echo "Could not clone branch/tag, attempting to checkout the commit by sha"
        git clone "$git_url" "$build_dir" &&
        git -C "$build_dir" checkout "$version"
    )
    set -x

    # Get the git reference
    local git_describe
    git_describe=$( git -C "$build_dir" describe --always --long --tags )
    printf "${git_describe#$package/}" > "$BUILDDIR/$package.git"

    mkdir -p "${ARTIFACTDIR:?}/sbom" "$ARTIFACTDIR/licenses" "$ARTIFACTDIR/owners"
    local repository=${source_url#*://*/}
    local commit
    commit=$( git -C "$build_dir" rev-parse HEAD )
    local vcs_url
    vcs_url=$(printf 'git+%s@%s' "$source_url" "$commit" | jq -sRr @uri)
    local purl
    purl=$(printf 'pkg:generic/%s/%s@%s' "${repository%/*}" "$package" "$version")
    printf '%s?arch=%s&vcs_url=%s\n' "$purl" "$DISTRIBUTION_ARCHITECTURE" "$vcs_url" \
        > "$ARTIFACTDIR/sbom/$package.sbom"
    # the binary's package, for the SBOM (95-prepare-sbom.sh)
    jq -n --arg path "/usr/bin/$package" --arg purl "$purl" '{($path): $purl}' > "$ARTIFACTDIR/owners/$package.json"

    # If binary is cached, skip compilation
    local snapshot toolchain env_hash
    snapshot=$(jq -r .Snapshot "$MKOSI_CONFIG") || return 1
    toolchain=$(mkosi-chroot bash -ec 'cd "$1" && rustc -vV && cargo -V' _ "/build/$package") || return 1
    env_hash=$(
        {
            printf '%s\0' "$snapshot" "$toolchain" "$cargo_package" "$extra_features" "$extra_rustflags" "${CARGO_PROFILE_RELEASE_PANIC:-}"
            declare -f build_rust_package
        } | sha256sum | cut -c1-12
    ) || return 1
    local cached_binary="$BUILDDIR/${package}-${git_describe#${package}/}-$env_hash/$package"
    local cached_licenses="${cached_binary%/*}/licenses.json"
    if [ -f "$cached_binary" ] && [ -f "$cached_licenses" ] && grep -aFq .dep-v0 "$cached_binary"; then
        echo "Using cached binary for $package version $version"
        if [ -n "${extra_features}" ]; then
            echo "| \`$package\`  | \`$version\` (\`$git_describe\`, features: ${extra_features})  | reused from cache | \`$( du -sh $cached_binary | cut -f1 )\`  |   |" >> "$BUILDDIR/manifest.md"
        else
            echo "| \`$package\`  | \`$version\` (\`$git_describe\`)  | reused from cache | \`$( du -sh $cached_binary | cut -f1 )\`  |   |" >> "$BUILDDIR/manifest.md"
        fi
        cp "$cached_binary" "$dest_path"
        cp "$cached_licenses" "$ARTIFACTDIR/licenses/$package.json"
        return
    fi

    # Define Rust flags for reproducibility
    local rustflags=(
        "-C target-cpu=generic"
        "-C link-arg=-Wl,--build-id=none"
        "-C symbol-mangling-version=v0"
        "-L /usr/lib/x86_64-linux-gnu"
    )

    # add extra flags from .cargo/config.toml
    local cargoflags
    if [[ -f $build_dir/.cargo/config.toml ]] && cargoflags=$( mkosi-chroot dasel -f /build/$package/.cargo/config.toml -r toml 'build.rustflags' --pretty=false -w json ); then
        cargoflags=$( echo "$cargoflags" | jq -r '. | join(" ")' )
        local rustflags+=( "$cargoflags" )
    fi

    # Build inside mkosi chroot
    local ts
    ts=$( date +%s )
    mkosi-chroot bash -c "
        unset DESTDIR CARGO_PROFILE_RELEASE_PANIC
        export RUSTFLAGS='${rustflags[*]} ${extra_rustflags}' \
               CARGO_PROFILE_RELEASE_LTO='thin' \
               CARGO_PROFILE_RELEASE_CODEGEN_UNITS='1' \
               ${CARGO_PROFILE_RELEASE_PANIC:+CARGO_PROFILE_RELEASE_PANIC='$CARGO_PROFILE_RELEASE_PANIC'} \
               CARGO_PROFILE_RELEASE_INCREMENTAL='false' \
               CARGO_PROFILE_RELEASE_OPT_LEVEL='3' \
               CARGO_TERM_COLOR='never'
        cd '/build/$package'
        cargo fetch --locked &&
        cargo metadata --frozen --format-version 1 > /build/$package/cargo-metadata.json &&
        cargo auditable build --release --frozen ${extra_features:+--features $extra_features} --package $cargo_package
    "
    local seconds
    seconds=$(( $( date +%s ) - ts ))
    local duration
    duration=$( printf "%dm%ds" $(( seconds / 60 )) $(( seconds % 60 )) )

    # Cache and install the built binary
    mkdir -p "$( dirname $cached_binary )"
    install -m 755 "$build_dir/target/release/$package" "$cached_binary"
    install -m 755 "$cached_binary" "$dest_path"

    #
    # licenses for the SBOM (95-gen-sbom.sh), because syft finds none for the
    # crates in a binary: each crate by its purl, and this binary by its purl
    # and path.  Cargo's old "/" separator means OR
    #
    jq --arg crate "$cargo_package" --arg purl "$purl" --arg path "/usr/bin/$package" '
        [.packages[] | select(.license) | (.license | gsub(" */ *"; " OR ")) as $license
          | {key: "pkg:cargo/\(.name)@\(.version)", value: $license},
            (select(.name == $crate and .source == null) | {key: ($purl, $path), value: $license})]
        | from_entries' "$build_dir/cargo-metadata.json" > "$cached_licenses"
    cp "$cached_licenses" "$ARTIFACTDIR/licenses/$package.json"

    echo "| \`$package\`  | \`$version\` (\`$git_describe\`, ${extra_features})  | built  | \`$( du -sh $cached_binary | cut -f1 )\`  | \`$duration\`  |" >> "$BUILDDIR/manifest.md"
}
