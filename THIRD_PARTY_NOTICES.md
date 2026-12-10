# Third-party notices

The root MIT license applies to the project's original code and documentation.
The files below are excluded from that grant. Copyright and license notices in
individual files continue to govern those files.

| Files | Terms |
|---|---|
| [Azure provisioning script](mkosi.profiles/azure/mkosi.extra/usr/bin/azure-complete-provisioning) | Adapted from a [Microsoft Learn sample](https://learn.microsoft.com/en-us/azure/virtual-machines/linux/no-agent#bash-script). Copyright Microsoft Corporation. The script carries the [Microsoft MIT notice](https://github.com/MicrosoftDocs/azure-docs/blob/main/LICENSE-CODE). |
| [Google NVMe identifier](mkosi.profiles/gcp/mkosi.extra/usr/lib/udev/google_nvme_id) and [GCE disk naming rules](mkosi.profiles/gcp/mkosi.extra/usr/lib/udev/rules.d/65-gce-disk-naming.rules) | Copyright Google Inc. [Apache-2.0](LICENSES/Apache-2.0.txt). |
| [GCP BadAML kernel patch](mkosi.profiles/gcp/kernel/patches/0001-acpi-gcp-block-aml-systemmemory-ram-access.patch) | The added `sandbox.h` and upstream `exregion.c` carry [BSD-3-Clause](LICENSES/BSD-3-Clause.txt) OR [GPL-2.0-only](LICENSES/GPL-2.0-only.txt). See the patch and upstream source for copyright notices. |
| [Kernel changelog timestamp patch](shared/kernel/patches/0001-kbuild-deb-pkg-use-KBUILD_BUILD_TIMESTAMP-for-the-changelog.patch) | Linux kernel patch. Distribute with the corresponding kernel source under [GPL-2.0-only](LICENSES/GPL-2.0-only.txt). |

Built images contain software under the licenses of their respective components.
Image releases include a `*.debian-copyright.tgz` asset containing the installed
Debian packages' copyright files and Debian's common license texts. The SBOM
identifies Debian packages and additional binaries built or installed separately.
Corresponding source requirements for distributed binaries are governed by the
applicable component licenses.
