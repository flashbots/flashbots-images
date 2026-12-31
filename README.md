# Flashbots Images 📦⚡📦

**Reproducible hardened Linux images for confidential computing and safe MEV**

This repository provides a toolkit for building minimal, hardened Linux images
designed for confidential computing environments and MEV (Maximum Extractable
Value) applications. Built on mkosi and Nix, it provides reproducible,
security-focused Linux distributions with strong network isolation, attestation
capabilities, and blockchain infrastructure support.

It contains our [bottom-of-block searcher sandbox](https://collective.flashbots.net/t/searching-in-tdx/3902)
infrastructure, along with any future TDX projects we implement.

For more information about this repository, see
[the Flashbots collective post](https://collective.flashbots.net/t/beyond-yocto-exploring-mkosi-for-tdx-images/4739).

## 🌟 Features

- **Reproducible Builds**: Deterministic image generation using Nix and frozen Debian snapshots
- **Confidential Computing**: Built-in support for Intel TDX and remote attestation
- **Minimal Attack Surface**: Uses very few packages (20Mb base)
- **Flexible Deployment**: Support for Bare Metal TDX, QEMU, and GCP

## 🚀 Quick Start

### Prerequisites

By default, builds run inside a [Lima](https://lima-vm.io/) VM, which requires installing Lima prior to using this repository. This works on both Mac and Linux and requires no other dependencies.

Alternatively, it is possible to build natively with [Nix](https://nixos.org/download/) by creating a `.bypass-lima` file in the repo root. Reproducible builds are only supported on standard Debian Bookworm/Trixie installations, but other distros with a recent systemd installation should work too. This is not the recommended way of reproducing official Flashbots images.

### Building Images

Build the image:

```bash
# Build the Flashbox (searcher sandbox) image
make build IMAGE=flashbox-l1

# Build with development tools
make build-dev IMAGE=flashbox-l1

# View all available targets
make help
```

### Measuring TDX Boot Process

**Export TDX measurements** for the built image:
```bash
make measure
```

This generates measurement files in the `build/` directory for attestation and verification.

Alternatively, to get image hashes for 'portable measurement policies':

```bash
make measure-portable
```

This will create a file `build/portable_measurements.json` which can be used for [portable measurement policies](https://github.com/flashbots/attested-tls/tree/main/crates/attestation#portable-measurement-policies).

To require GCP provenance as well as the image measurements:

```bash
make measure-portable-gcp
```

This also generates `build/portable_measurements.json` and writes a policy with `attestation_type: "gcp-tdx"` to `build/measurements-gcp.json`, ready to pass to `attested-tls-proxy --measurements-file`. Both portable measurement targets accept `FILE=/path/to/image.efi` (default: `build/latest.efi`).

### Running Images

**Add yourself to the kvm group** (to run QEMU without sudo):
```bash
sudo usermod -aG kvm $USER
# Log out and back in for the change to take effect
```

**Create persistent storage** (for stateful applications):
   ```bash
   qemu-img create -f qcow2 persistent.qcow2 2048G
   ```

**Run QEMU**:
  ```bash
  qemu-system-x86_64 \
    -enable-kvm \
    -machine type=q35,smm=on \
    -m 16384M \
    -nographic \
    -drive if=pflash,format=raw,readonly=on,file=/usr/share/edk2/x64/OVMF_CODE.secboot.4m.fd \
    -drive file=/usr/share/edk2/x64/OVMF_VARS.4m.fd,if=pflash,format=raw \
    -kernel build/latest.efi \
    -netdev user,id=net0,hostfwd=tcp::2222-:22,hostfwd=tcp::8080-:8080 \
    -device virtio-net-pci,netdev=net0 \
    -device virtio-scsi-pci,id=scsi0 \
    -drive file=persistent.qcow2,format=qcow2,if=none,id=disk0 \
    -device scsi-hd,drive=disk0,bus=scsi0.0,channel=0,scsi-id=0,lun=10
  ```

**With TDX confidential computing** (requires TDX-enabled hardware/hypervisor):
  ```bash
  qemu-system-x86_64 \
    -accel kvm \
    -machine type=q35,kernel_irqchip=split,confidential-guest-support=tdx0 \
    -object tdx-guest,id=tdx0 \
    -cpu host,-kvm-steal-time,-kvmclock \
    -m 16384M \
    -nographic \
    -kernel build/latest.efi \
    # ... rest of options same as above
  ```

**With SEV-SNP confidential computing** (experimental, requires an SEV-SNP host with Linux 6.18 and QEMU 11.2 or newer):
  ```bash
  qemu-system-x86_64 \
    -accel kvm \
    -machine type=q35,kernel_irqchip=split,confidential-guest-support=sev0,memory-backend=ram0 \
    -object memory-backend-memfd,id=ram0,size=16384M,share=true \
    -object sev-snp-guest,id=sev0,cbitpos=51,reduced-phys-bits=1,policy=0x30000,kernel-hashes=on,secure-tsc=on \
    -cpu EPYC-Turin-v1 \
    -smp 8 \
    -m 16384M \
    -nographic \
    -bios OVMF.amdsev.fd \
    -kernel build/latest.efi \
    # ... rest of options same as above
  ```

  The firmware must be an OVMF build of `OvmfPkg/AmdSev/AmdSevX64.dsc`. `kernel-hashes=on` puts the hash of the image into the launch measurement, and a missing or different image then stops the boot. The CPU model and the number of vCPUs are part of the measurement too. Calculate the expected value with:

  ```bash
  attest measure snp build/latest.efi --firmware OVMF.amdsev.fd --cpu EPYC-Turin --vcpus 8 --secure-tsc
  ```

  `attested-tls-proxy` accepts the output of this command as `--measurements-file`.

> [!NOTE]
>
> Depending on your Linux distro, these commands may require changing the
> supplied OVMF paths or installing your distro's OVMF package.

> [!NOTE]
>
> Running `systemctl status` generates a report with an `unmerged-bin` taint. That's
> expected.
>
> See [bug report #1085370](https://bugs.debian.org/cgi-bin/bugreport.cgi?bug=1085370)
> for details.

## Building Without Lima

1. Install [Nix](https://nixos.org/download/) and enable flakes in `~/.config/nix/nix.conf`:

    ```conf
    experimental-features = nix-command flakes
    ```

2. Create a `.bypass-lima` file in the repo root:

    ```bash
    touch .bypass-lima
    ```

Then build as normal with `make build IMAGE=...`.

### Troubleshooting

- If you encounter `mkosi was forbidden to unshare namespaces`, try
adding an apparmor profile like so:

  ```bash
    sudo cat <<EOF > /etc/apparmor.d/mkosi
    abi <abi/4.0>,
    include <tunables/global>

    /nix/store/*-mkosi-*/bin/mkosi flags=(default_allow) {
      userns,
    }
    EOF

    sudo systemctl reload apparmor
  ```

- If you encounter `unshare: setgroups failed: Operation not permitted`,
try to disable apparmor's restriction:

  ```bash
  sudo sysctl kernel.apparmor_restrict_unprivileged_userns=0

  sudo -c 'echo "kernel.apparmor_restrict_unprivileged_userns=0" >> /etc/sysctl.conf'
  ```

- If you encounter `bootctl: unrecognized option '--root=/buildroot'`, you'll need to upgrade to a newer version of systemd (at least v250), which is only supported by recent versions of Ubuntu/Debian.

## 📖 Documentation

- [Development Guide](DEVELOPMENT.md) - Comprehensive guide for creating new modules and extending existing ones
- [Flashbox L1 Module Guide](modules/flashbox/flashbox-l1/readme.md) - Detailed documentation for the MEV searcher environment
