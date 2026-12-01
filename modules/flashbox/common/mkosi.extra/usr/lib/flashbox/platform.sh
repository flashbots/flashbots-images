# Detect GCP from the local SMBIOS product name or system vendor.
is_gcp() {
    local field
    for field in /sys/class/dmi/id/{product_name,sys_vendor}; do
        if [[ -r "$field" && "$(< "$field")" == "Google Compute Engine"* ]]; then
            return 0
        fi
    done
    return 1
}
