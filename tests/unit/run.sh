#!/usr/bin/env bash
# Runs the unit tests as root in a Debian trixie container.
# Usage: tests/unit/run.sh [pytest args]
# Runs on Docker's native platform; set UNIT_TEST_PLATFORM (linux/amd64) for another.
set -euo pipefail

dir=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$dir/../.." && pwd)
native=$(docker version --format '{{.Server.Os}}/{{.Server.Arch}}')
export DOCKER_DEFAULT_PLATFORM=${UNIT_TEST_PLATFORM:-$native}
image=$(docker build -q "$dir")
# The image's own setting, applied by Docker as /proc/sys is read-only in there.
sysctl=$(sed -n 's/^\(net[^ ]*\) = /\1=/p' "$repo/modules/flashbox/flashbox-jit/mkosi.extra/etc/sysctl.d/95-jit-router.conf")
# SYS_PTRACE: root on the box has it, and trim-log needs it to look at delay-pipe.
# NET_ADMIN and SYS_ADMIN: the firewall tests make network namespaces, enter them
# and load the image's rules there. The device and the two security options: pasta
# makes its own interface and sandbox.
exec docker run --rm --cap-add SYS_PTRACE --cap-add NET_ADMIN --cap-add SYS_ADMIN \
    --device /dev/net/tun --security-opt apparmor=unconfined --security-opt seccomp=unconfined \
    --sysctl "$sysctl" -v "$repo:/repo:ro" -w /repo/tests/unit -e PYTHONDONTWRITEBYTECODE=1 \
    "$image" pytest -p no:cacheprovider "$@"
