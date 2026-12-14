#!/usr/bin/env bash
set -euo pipefail

# Ensure deterministic ordering of uid and gids before debloating
# See Debian issue #963788
mkosi-chroot pwck  --sort >/dev/null
mkosi-chroot grpck --sort >/dev/null

# Remove all logs and cache, but keep directory structure intact
find "$BUILDROOT/var/log" -type f -delete
find "$BUILDROOT/var/cache" -type f -delete

debloat_paths=(
    "/etc/machine-id"
    "/etc/*-"
    "/etc/ssh/ssh_host_*_key*"
    "/usr/share/man"
    "/usr/share/info"
    "/usr/share/locale"
    "/usr/share/gcc"
    "/usr/share/gdb"
    "/usr/share/lintian"
    "/usr/share/perl5/debconf"
    "/usr/share/debconf"
    "/usr/share/initramfs-tools"
    "/usr/share/polkit-1"
    "/usr/share/bug"
    "/usr/share/menu"
    "/usr/share/systemd"
    "/usr/share/zsh"
    "/usr/share/mime"
    "/usr/lib/modules"
    "/usr/lib/udev/hwdb.d"
    "/usr/lib/udev/hwdb.bin"
    "/usr/lib/systemd/catalog"
    "/usr/lib/systemd/user"
    "/usr/lib/systemd/user-generators"
    "/usr/lib/tmpfiles.d/provision.conf"
    "/usr/lib/tmpfiles.d/credstore.conf"
    "/usr/lib/tmpfiles.d/static-nodes-permissions.conf"
    "/usr/lib/tmpfiles.d/20-systemd-ssh-generator.conf"
    "/usr/lib/pcrlock.d"
    "/var/lib/ucf"
    "/etc/credstore"
    "/nix"
    "/.cache"
)

if [[ ! "${PROFILES:-}" == *"devtools"* ]]; then
    debloat_paths+=(
        "/usr/share/bash-completion"
    )
fi

# Modules can skip debloat paths via SKIP_DEBLOAT_PATHS_* env vars (space-separated)
skip_paths=()
for var in "${!SKIP_DEBLOAT_PATHS@}"; do
    skip_paths+=(${!var})
done
if [[ -n "${KERNEL_MODULES:-}" ]]; then
    skip_paths+=("/usr/lib/modules")
fi
skip=" ${skip_paths[*]} "

for p in "${debloat_paths[@]}"; do
    if [[ "$skip" == *" $p "* ]]; then
        echo "Skipping $p"
        continue
    fi
    echo "Debloating $p"
    rm -rf $BUILDROOT$p
done

#
# /usr/share/doc: keep the license files of the packages (the copyright files,
# the kernel's too), remove the rest.  The copyright files refer to the license
# texts in /usr/share/common-licenses, which stays.  Some doc directories are
# links to another package's: keep them, unless they no longer lead anywhere
#
doc=$BUILDROOT/usr/share/doc
if [[ "$skip" == *" /usr/share/doc "* ]]; then
    echo "Skipping /usr/share/doc"
elif [[ -d "$doc" ]]; then
    echo "Debloating /usr/share/doc, except the copyright files"
    find "$doc" -mindepth 1 ! -type d ! -xtype d ! -name copyright -delete
    find "$doc" -mindepth 1 -type d -empty -delete
    find "$doc" -mindepth 1 -xtype l -delete
fi
