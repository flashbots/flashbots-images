#!/usr/bin/env bash
# Refuses to build an image with unsafe pins or router settings.
# Usage: check-config.sh <etc-dir>, the directory with pins and settings/*.env.
#
# prepare joins common.env and one location's file, and systemd reads the result
# as an EnvironmentFile: the last value of a name wins. prepare then runs with
# these variables too. So only known names pass, and only values that systemd
# keeps exactly as they are written. Messages never repeat a value.
set -euo pipefail
export LC_ALL=C

etc=${1:?usage: check-config.sh <etc-dir>}
etc=${etc%/}
locations=(staging-us us eu ap)
# The network rules, the log's 5-minute delay and the attestation rely on these.
declare -A fixed=(
    [JIT_ATTESTED_TLS]=true
    [JIT_ATTESTATION_SOCKET]=/run/attestation-provider/attestation.sock
    [JIT_DECISION_LOG]=/run/jit-router-log/bob.log
    [ETH_RPC_URL]=http://127.0.0.1:8545
    [HTTP_ADDR]=127.0.0.1:8081
)
route_port=0.0.0.0:50051 # also the router's default
credential='(KEY|TOKEN|SECRET|PASSWORD|PASS|CREDENTIAL)S?'
visible="settings are measured and visible, so they can't hold a secret"
zeros=$(printf '%064d' 0)
failed=0

problem() {
    echo "check-config: $1" >&2
    failed=1
}

notice() { echo "check-config: notice: $1" >&2; }

# Stops at once if the files are wrong: other messages would only follow from it.
check_files() {
    local names=(pins) missing=() name path
    for name in common "${locations[@]}"; do names+=("settings/$name.env"); done
    [[ ! -L $etc ]] || problem 'the directory is a symlink'
    [[ ! -L $etc/settings ]] || problem 'settings is a symlink'
    for name in "${names[@]}"; do
        if [[ -L $etc/$name ]]; then
            problem "$name is a symlink"
        elif [[ ! -f $etc/$name ]]; then
            missing+=("$name")
        fi
    done
    if ((${#missing[@]})); then
        problem "missing in etc/jit-router: ${missing[*]}"
    fi
    shopt -s nullglob dotglob
    for path in "$etc"/settings/*; do
        name=settings/${path##*/}
        [[ " ${names[*]} " == *" $name "* ]] || problem "$(printf '%q' "$name") is not expected"
    done
    ((!failed)) || exit 1
}

# Also refuses CR and NUL: systemd ends a line at a CR, and bash drops a NUL.
printable() { # path name
    (($(tr -d '\n\040-\176' <"$1" | wc -c) != 0)) || return 0
    problem "$2 has a character that is not printable ASCII"
    return 1
}

check_name() { # name where
    case $1 in
        JIT_BOX_LOCATION | JIT_OPERATOR_*)
            problem "$2: $1 is set on the box, not in the image" ;;
        JIT_ADMIN_* | JIT_CH_* | JIT_CAPTURE_* | JIT_ROUTER_SERVICE_* | JIT_STATE_DIFF_*)
            problem "$2: $1 is not allowed on the box" ;;
        JIT_BUILDER_KEYS) ;; # hashes of public keys
        JIT_* | ETH_RPC_URL | GRPC_ADDR | HTTP_ADDR | PAMM_QUOTE_STREAM_URL)
            [[ ! _$1_ =~ _${credential}_ ]] || problem "$2: $1 looks like a credential: $visible" ;;
        *) problem "$2: $1 is not a known setting" ;;
    esac
}

# Reads a settings file into `values`, over what is there.
declare -A values
read_settings() { # name
    local file=$etc/settings/$1.env line where name value number=0
    local -A seen=()
    printable "$file" "$1.env" || return 0
    while IFS= read -r line || [[ -n $line ]]; do
        number=$((number + 1))
        where="$1.env line $number"
        # After a comment that ends in a backslash, systemd versions differ.
        [[ -n $line && ! $line =~ ^#[^\\]*$ ]] || continue
        if [[ ! $line =~ ^([A-Z][A-Z0-9_]*)=(.*)$ ]]; then
            problem "$where is not NAME=value, a comment or empty"
            continue
        fi
        name=${BASH_REMATCH[1]} value=${BASH_REMATCH[2]}
        check_name "$name" "$where"
        [[ -z ${seen[$name]:-} ]] || problem "$where: $name is there twice"
        seen[$name]=1
        # systemd keeps double quotes inside a value that starts with another
        # character. Only a flat JSON object of numbers needs them.
        if [[ ! $value =~ ^[A-Za-z0-9._:/?=\&,-]*$ \
            && ! $value =~ ^\{\"[A-Z0-9_]+\":[0-9]+(,\"[A-Z0-9_]+\":[0-9]+)*\}$ ]]; then
            problem "$where: the value of $name has characters that are not allowed"
        fi
        # The characters above already exclude the @ of a URL with a user or password.
        if [[ ${value^^} =~ [?\&]([^=\&?]*[^A-Z0-9=\&?])?${credential}([^A-Z0-9=\&?][^=\&?]*)?([=\&?]|$) ]]; then
            problem "$where: $name has a URL parameter that looks like a credential: $visible"
        fi
        values[$name]=$value
    done <"$file"
}

# The router doesn't start with a list that this refuses. An id may have several keys.
check_builders() { # keys location
    local builder='builder-[0-9]+=[0-9a-f]{64}' entry id key
    local -a entries
    local -A ids=() owner=()
    if [[ ! $1 =~ ^$builder(,$builder)*$ ]]; then
        problem "$2: JIT_BUILDER_KEYS must be builder-<number>=<64 lowercase hex>, separated by commas"
        return 0
    fi
    IFS=, read -ra entries <<<"$1"
    for entry in "${entries[@]}"; do
        id=${entry%%=*} key=${entry#*=}
        ((${#id} <= 32)) || problem "$2: JIT_BUILDER_KEYS has an id of more than 32 characters"
        [[ ${owner[$key]:-$id} == "$id" ]] || problem "$2: JIT_BUILDER_KEYS has the same key under two ids"
        ids[$id]=1 owner[$key]=$id
    done
    ((${#ids[@]} <= 4)) || problem "$2: JIT_BUILDER_KEYS has more than 4 ids"
    [[ -z ${owner[$zeros]:-} ]] \
        || notice "$2: JIT_BUILDER_KEYS has a placeholder of zeros, which matches no builder"
}

check_location() { # location
    local name
    values=()
    read_settings common
    read_settings "$1"
    for name in "${!fixed[@]}"; do
        [[ ${values[$name]:-} == "${fixed[$name]}" ]] || problem "$1: $name must be ${fixed[$name]}"
    done
    [[ ${values[GRPC_ADDR]-$route_port} == "$route_port" ]] \
        || problem "$1: GRPC_ADDR must be $route_port or absent"
    [[ ${values[JIT_BOX_NAME]:-} =~ ^[a-z0-9-]{1,32}$ ]] \
        || problem "$1: JIT_BOX_NAME must be 1 to 32 characters of a-z, 0-9 and -"
    check_builders "${values[JIT_BUILDER_KEYS]:-}" "$1"
}

check_pins() {
    local line number=0 router=''
    local -A seen=()
    printable "$etc/pins" pins || return 0
    while IFS= read -r line || [[ -n $line ]]; do
        number=$((number + 1))
        if [[ ! $line =~ ^([0-9a-f]{64})\ \ ([A-Za-z0-9_][A-Za-z0-9._-]*)$ ]]; then
            problem "pins line $number is not <64 lowercase hex>, two spaces and a name"
            continue
        fi
        [[ -z ${seen[${BASH_REMATCH[2]}]:-} ]] || problem "pins line $number: the name is there twice"
        seen[${BASH_REMATCH[2]}]=1
        [[ ${BASH_REMATCH[2]} != jit-router ]] || router=${BASH_REMATCH[1]}
    done <"$etc/pins"
    if [[ -z $router ]]; then
        problem 'pins has no jit-router'
    elif [[ $router == "$zeros" ]]; then
        notice 'pins has a placeholder of zeros for jit-router, which matches no binary'
    fi
}

check_files
check_pins
for location in "${locations[@]}"; do
    check_location "$location"
done
exit "$failed"
