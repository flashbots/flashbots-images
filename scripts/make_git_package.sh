#!/usr/bin/env bash
#
# Env vars:
#   Required (set by mkosi):
#     DESTDIR, BUILDROOT, BUILDDIR, GOCACHE
#   Optional (caller-controlled):
#     MAKE_GIT_PACKAGE_CACHE_KEY_EXTRA — extra input to the cache key.
#       Set by callers in mkosi.build to invalidate cached binaries
#       when build-env state outside $build_cmd changes. See the
#       env_hash computation in make_git_package below.

make_git_package() {
    local package="$1"
    local version="$2"
    local git_url="$3"
    local build_cmd="$4"
    # All remaining arguments are artifact mappings in src:dest format

    mkdir -p "$DESTDIR/usr/bin"

    # Clone the repository
    local build_dir="$BUILDROOT/build/$package"
    local source_url=$git_url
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

    mkdir -p "${ARTIFACTDIR:?}/sbom"
    local repository=${source_url#*://*/}
    local commit
    commit=$( git -C "$build_dir" rev-parse HEAD )
    local vcs_url
    vcs_url=$(printf 'git+%s@%s' "$source_url" "$commit" | jq -sRr @uri)
    local purl
    purl=$(printf 'pkg:generic/%s/%s@%s' "${repository%/*}" "$package" "$version")
    printf '%s?arch=%s&vcs_url=%s\n' "$purl" "$DISTRIBUTION_ARCHITECTURE" "$vcs_url" \
        > "$ARTIFACTDIR/sbom/$package.sbom"

    #
    # SPDX license for the SBOM (95-gen-sbom.sh), from the license files at the
    # top of the checkout.  shortcut: several files are joined with AND, but in a
    # dual-licensed repository (LICENSE-MIT, LICENSE-APACHE) they mean OR; and a
    # GPL text can't tell -only from -or-later, which the source headers state
    #
    local license
    license=$(
        find "$build_dir" -maxdepth 1 -xtype f \( -iname 'licen[cs]e*' -o -iname 'copying*' \) | sort |
            askalono --format json identify --batch |
            jq -rs '[.[].result.license.name // empty] | unique | join(" AND ")'
    )
    [ -n "$license" ] || echo "No license found for $package in $source_url at $version" >&2

    local env_hash
    env_hash=$(
        {
            # We hash the build_cmd into the cache dir to catch
            # RUSTFLAGS / GOFLAGS / cargo profile / command shape changes.
            printf '%s' "$build_cmd"
            # Callers can also inject additional inputs. Useful for things like
            # RUST_VERSION (if installed via rustup), so that changing
            # the Rust toolchain invalidates cached Rust binaries.
            printf '%s' "${MAKE_GIT_PACKAGE_CACHE_KEY_EXTRA:-}"
        } | sha256sum | cut -c1-12
    )
    local cache_dir="$BUILDDIR/${package}-${git_describe#${package}/}-${env_hash}"

    # Use cached artifacts if available
    if [ -n "$cache_dir" ] && [ -d "$cache_dir" ] && [ "$(ls -A "$cache_dir" 2>/dev/null)" ]; then
        echo "Using cached artifacts for $package version $version"
        echo "| \`$package\`  | \`$version\` (\`$git_describe\`)  | reused from cache  | \`$( du -sh $cache_dir | cut -f1 )\`  |   |" >> "$BUILDDIR/manifest.md"
        for artifact_map in "${@:5}"; do
            local src="${artifact_map%%:*}"
            local dest="${artifact_map#*:}"
            mkdir -p "$(dirname "$DESTDIR$dest")"
            if [ -d "$cache_dir/$src" ]; then
                mkdir -p "$DESTDIR$dest"
                cp -r "$cache_dir/$src"/* "$DESTDIR$dest/"
            else
                install -m 755 "$cache_dir/$src" "$DESTDIR$dest"
            fi
        done
        make_git_package_sbom "$package" "$license" "$purl" "${@:5}"
        return 0
    fi

    # Build from source
    local ts
    ts=$( date +%s )
    mkosi-chroot bash -c "unset DESTDIR && cd '/build/$package' && $build_cmd"
    local seconds
    seconds=$(( $( date +%s ) - ts ))
    local duration
    duration=$( printf "%dm%ds" $(( seconds / 60 )) $(( seconds % 60 )) )

    # Copy artifacts to image and cache
    for artifact_map in "${@:5}"; do
        local src="${artifact_map%%:*}"
        local dest="${artifact_map#*:}"

        # Copy the built artifact to the destination
        if [ -d "$build_dir/$src" ]; then
            mkdir -p "$DESTDIR$dest"
            cp -r "$build_dir/$src"/* "$DESTDIR$dest/"
        else
            mkdir -p "$(dirname "$DESTDIR$dest")"
            install -m 755 "$build_dir/$src" "$DESTDIR$dest"
        fi

        # Cache artifact
        mkdir -p "$cache_dir"
        if [ -d "$build_dir/$src" ]; then
            mkdir -p "$cache_dir/$src"
            cp -r "$build_dir/$src"/* "$cache_dir/$src/"
        else
            mkdir -p "$( dirname $cache_dir/$src )"
            cp "$build_dir/$src" "$cache_dir/$src"
        fi
    done

    make_git_package_sbom "$package" "$license" "$purl" "${@:5}"
    echo "| \`$package\`  | \`$version\` (\`$git_describe\`)  | built  | \`$( du -sh $cache_dir | cut -f1 )\`  | \`$duration\`  |" >> "$BUILDDIR/manifest.md"
}

# SBOM (95-prepare-sbom.sh): the files the package installed, by path, with its
# purl (owners) and its license (licenses), and its license by its purl
make_git_package_sbom() {
    local package=$1 license=$2 purl=$3 artifact_map files
    files=$(
        for artifact_map in "${@:4}"; do
            find "$DESTDIR${artifact_map#*:}" -type f
        done | jq -Rn --arg destdir "$DESTDIR" '[inputs | ltrimstr($destdir)]'
    )
    mkdir -p "$ARTIFACTDIR/owners" "$ARTIFACTDIR/licenses"
    jq -n --argjson files "$files" --arg purl "$purl" '$files | map({key: ., value: $purl}) | from_entries' \
        > "$ARTIFACTDIR/owners/$package.json"
    [ -n "$license" ] || return 0
    jq -n --argjson files "$files" --arg purl "$purl" --arg license "$license" \
        '[$purl] + $files | map({key: ., value: $license}) | from_entries' \
        > "$ARTIFACTDIR/licenses/$package.json"
}
